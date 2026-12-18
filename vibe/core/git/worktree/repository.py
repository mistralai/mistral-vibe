from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum, auto
from functools import cached_property, partial
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import time
from typing import Any, Literal
from uuid import uuid4

from vibe.core.git.errors import GitError
from vibe.core.git.repo import (
    GitRepo,
    GitStatus,
    RepoPaths,
    _git_python,
    _repository_filter_overrides,
    commit_is_stored,
    has_indexed_submodules,
    repository_is_trusted,
    sanitized_git,
    untrusted_status_options,
)
from vibe.core.git.worktree.copy_on_write import (
    CopyOnWriteOutcome,
    evict_unused as evict_unused_templates,
    populate as populate_from_template,
    remove_tree,
    schedule_refresh as schedule_template_refresh,
    templates_root,
)
from vibe.core.git.worktree.naming import (
    worktree_name_from_text,
    worktree_name_with_suffix,
)
from vibe.core.git.worktree.progress import (
    WorktreeCreationPhase,
    WorktreeCreationProgress,
    WorktreeProgressCallback,
)
from vibe.core.git.worktree.record import (
    CLAIMS_DIR_NAME,
    RECORD_FILENAME,
    TEMPLATES_DIR_NAME,
    TRASH_DIR_NAME,
    UnremovableMark,
    WorktreeClaim,
    WorktreeRecord,
    WorktreeRecordError,
    WorktreeRecoveryRecord,
    WorktreeRemovalRunningError,
    managed_bucket_name,
    unattached_and_young,
    worktree_prune_lock,
)
from vibe.core.paths import WORKTREES_DIR
from vibe.core.trusted_folders import TrustedFoldersManager, trusted_folders_manager
from vibe.core.utils.slug import create_slug
from vibe.observability.logging import logger

_INVALID_WORKTREE_NAME_CHARS = frozenset('<>:"/\\|?*')
_WORKTREE_REV_PARSE_PARTS = 2
_AUTO_WORKTREE_BRANCH_PREFIX = "vibe/"
_MAX_AUTO_WORKTREE_ATTEMPTS = 100
_REMOVAL_POLL_SECONDS = 0.25
# Under `refs/vibe/` rather than `refs/heads/`, so a snapshot never appears in
# the branch picker, in `git branch`, or as something to push. It is a way back
# to work removed by explicit deletion or automatic retention.
SNAPSHOT_REF_PREFIX = "refs/vibe/reaped"
# Hex digits of the snapshot commit in its ref's name: enough to never meet
# two snapshots of one worktree name, short enough to type.
_SNAPSHOT_REF_SHA_DIGITS = 12
_RESERVED_WORKTREE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)


def snapshot_ref(name: str, commit: str) -> str:
    """The ref a snapshot of worktree ``name`` taken as ``commit`` is kept at.
    A suffix rather than a folder: a ``refs/vibe/reaped/<name>`` ref written
    before would block ``refs/vibe/reaped/<name>/...``.
    """
    return f"{SNAPSHOT_REF_PREFIX}/{name}-{commit[:_SNAPSHOT_REF_SHA_DIGITS]}"


class WorktreeError(GitError): ...


class WorktreeBeingRemovedError(WorktreeError):
    """A removal of the worktree is running, so nothing can take hold of it."""


class BrokenCheckoutError(WorktreeError): ...


class UntrustedSnapshotError(WorktreeError):
    """Saving the work would need repository config the user has not trusted."""


@dataclass(frozen=True)
class PendingSessionHold:
    """Temporary holder bridging worktree resolution and session attachment.

    Pruning must see the worktree as occupied before the session has an ID it
    can register as a durable holder. This hold closes that gap and is released
    after the session holder is installed, or when startup is abandoned.
    """

    claim: WorktreeClaim
    holder_id: str

    def release(self) -> None:
        self.claim.remove_holder(self.holder_id)


@dataclass(frozen=True, slots=True)
class RefreshedBase:
    """Where a new worktree branch starts, resolved and fetched ahead of time.

    Lets a caller refresh the start point while it waits on something else,
    such as a model naming the worktree, rather than after it. `ref` is None
    for a repository with no remote to start from.
    """

    ref: str | None


@dataclass(frozen=True)
class PreparedWorktree:
    name: str
    branch: str
    root: Path
    path: Path
    repo_root: Path
    base_commit: str
    created: bool
    branch_created: bool
    pending_hold: PendingSessionHold | None = None
    source_had_uncommitted_changes: bool = False
    trust_store: TrustedFoldersManager | None = field(
        default=None, compare=False, repr=False
    )
    # None when copy-on-write creation was not asked for, or nothing was created.
    copy_on_write: CopyOnWriteOutcome | None = None
    checkout_ms: int | None = None
    # The named branch existed before, locally or on the remote, rather than
    # starting fresh from the base.
    continues_branch: bool = False

    def inspect_for_cleanup(self) -> WorktreeCleanupState:
        """Inspect worktree state relative to the session-start HEAD.

        Commit counts intentionally use the worktree's current HEAD instead of
        the named branch so detached-HEAD commits still block cleanup. The
        walk stops at a parent that is not stored locally and does not count
        it. A count of zero still means HEAD is reachable from the
        session-start commit. When the session-start commit itself is not
        stored, or when Git cannot walk past a commit that is not stored,
        the commits are not counted, the checkout counts as not clean, and
        its whole contents are saved before any removal. With the start
        commit missing, an untrusted repository's snapshot refuses, since a
        removed submodule can no longer be told apart.
        """
        git = _git_python(self.root)
        try:
            repo = git.repo(self.root)
            options = untrusted_status_options(
                repo, self.trust_store, trust_root=self.repo_root
            )
            status_lines = (
                _unhooked(repo, trust_store=self.trust_store, trust_root=self.repo_root)
                .status("--porcelain", "--untracked-files=all", *options)
                .splitlines()
            )
            start_commit_missing = not commit_is_stored(repo, self.base_commit)
            new_commit_count: int | None = None
            if not start_commit_missing:
                for walk in (("--missing=allow-any", "--count"), ("--count",)):
                    try:
                        new_commit_count = int(
                            repo.git.rev_list(
                                *walk, f"{self.base_commit}..HEAD"
                            ).strip()
                        )
                    except git.git_command_error:
                        continue
                    break
            has_ignored_submodules = bool(
                options
                and has_indexed_submodules(
                    repo, base_commit=None if start_commit_missing else self.base_commit
                )
            )
        except (git.invalid_git_repository_error, git.no_such_path_error) as e:
            raise BrokenCheckoutError(
                f"Failed to inspect worktree {self.name!r}: {e!r}"
            ) from e
        except (git.git_command_error, GitError, ValueError) as e:
            raise WorktreeError(f"Failed to inspect worktree {self.name!r}: {e}") from e

        return WorktreeCleanupState(
            has_uncommitted_changes=has_ignored_submodules
            or any(not line.startswith("??") for line in status_lines),
            has_untracked_files=any(line.startswith("??") for line in status_lines),
            new_commit_count=new_commit_count,
            start_commit_missing=start_commit_missing,
        )

    def snapshot(self, *, admin_dir: Path | None = None) -> str:
        """Commit this worktree's whole state to a ref nothing checks out.

        Returns the ref, ``refs/vibe/reaped/<name>-<12 hex of the commit>``:
        the commit's own id makes it unique, so a later worktree given the
        same name never overwrites an earlier one's snapshot, and the same
        commit saved twice lands on the same ref. Callers keep the ref they
        are given; nothing derives it from the name. Raises when the state
        could not be saved, which is the caller's signal to keep the worktree
        instead of removing it.

        Explicit deletion and automatic retention can remove a worktree even
        when work was left behind. Untracked files are included; ignored files
        are not.

        Written through a second index, so the worktree's own is untouched: a
        failure here aborts the removal, and the worktree the user is then left
        with must be the one they had. That index lives in the worktree's own
        git directory, which the removal takes with it, rather than in a
        temporary directory that would outlive a crash.

        When ``admin_dir`` is given, git is opened directly on that validated
        admin directory with ``GIT_DIR``, ``GIT_COMMON_DIR``, and
        ``GIT_WORK_TREE`` pinned so a live ``.git`` file or ``commondir`` is
        never re-read.
        """
        git = _git_python(self.root)
        try:
            with git.repo(self.root if admin_dir is None else admin_dir) as repo:
                env: dict[str, str] = {}
                if admin_dir is not None:
                    env = {
                        "GIT_DIR": str(admin_dir),
                        "GIT_COMMON_DIR": str(admin_dir.parent.parent),
                        "GIT_WORK_TREE": str(self.root),
                    }
                with repo.git.custom_environment(**env):
                    if not repository_is_trusted(
                        repo, self.trust_store, trust_root=self.repo_root
                    ):
                        start_commit = (
                            self.base_commit
                            if commit_is_stored(repo, self.base_commit)
                            else None
                        )
                        if has_indexed_submodules(repo, base_commit=start_commit):
                            raise UntrustedSnapshotError(
                                "Cannot safely snapshot untrusted submodule contents; keep the worktree."
                            )
                        if start_commit is None:
                            raise UntrustedSnapshotError(
                                "Cannot safely snapshot without the commit the worktree "
                                "started from; keep the worktree."
                            )
                        if _repository_filter_overrides(
                            repo, cwd=self.root if admin_dir is not None else None
                        ):
                            # Disabled clean filters can leave already-smudged bytes in
                            # the snapshot; a later trusted restore would smudge again.
                            raise UntrustedSnapshotError(
                                "Cannot safely snapshot contents with untrusted Git filters; keep the worktree."
                            )
                    guarded = partial(
                        _unhooked,
                        cwd=self.root if admin_dir is not None else None,
                        trust_store=self.trust_store,
                        trust_root=self.repo_root,
                    )
                    index = (
                        Path(repo.git.rev_parse("--absolute-git-dir").strip())
                        if admin_dir is None
                        else admin_dir
                    )
                    with repo.git.custom_environment(
                        **env, GIT_INDEX_FILE=str(index / "index.vibe-snapshot")
                    ):
                        guarded(repo).read_tree("HEAD")
                        guarded(repo).add("--all", ".")
                        # Writing a tree can refresh index entries and invoke clean
                        # filters too, even after the guarded add above.
                        tree = guarded(repo).write_tree().strip()
                        head = guarded(repo).rev_parse("HEAD").strip()
                        commit = (
                            guarded(repo)
                            .commit_tree(
                                tree,
                                "-p",
                                head,
                                "-m",
                                f"vibe: state of worktree {self.name} before it was removed",
                            )
                            .strip()
                        )
                    ref = snapshot_ref(self.name, commit)
                    guarded(repo).update_ref(ref, commit)
        except WorktreeError:
            raise
        except (git.invalid_git_repository_error, git.git_command_error, GitError) as e:
            raise WorktreeError(
                f"Failed to snapshot worktree {self.name!r}: {e}"
            ) from e
        return ref

    def remove(self, *, delete_branch: bool = True) -> None:
        git = _git_python(self.repo_root)
        try:
            repo = git.repo(self.repo_root)
            repo.git.worktree("remove", "--force", str(self.root))
            if delete_branch:
                _unhooked(
                    repo, trust_store=self.trust_store, trust_root=self.repo_root
                ).branch("-D", self.branch)
        except (git.invalid_git_repository_error, git.git_command_error, GitError) as e:
            raise WorktreeError(f"Failed to remove worktree {self.name!r}: {e}") from e

    # Callers that own the process working directory must invoke this before
    # remove(); Windows refuses to delete a directory that is any process's cwd.
    # remove() itself must not chdir, because the app-server serves concurrent
    # sessions and resolves relative paths against the process cwd.
    def leave_if_current_directory(self) -> None:
        try:
            cwd = Path.cwd().resolve()
        except FileNotFoundError:
            os.chdir(self.repo_root)
            return
        if cwd.is_relative_to(self.root.resolve()):
            os.chdir(self.repo_root)


@dataclass(frozen=True)
class LinkedWorktree:
    name: str
    branch: str
    root: Path
    path: Path
    repo_root: Path


@dataclass(frozen=True)
class RetainedRepositoryMapping:
    root: Path
    cwd: Path


class WorktreeReleaseOutcome(StrEnum):
    REMOVED = auto()
    KEPT_DIRTY = auto()
    KEPT_IN_USE = auto()
    KEPT_UNMANAGED = auto()
    KEPT_CANCELLED = auto()
    NOT_FOUND = auto()


@dataclass(frozen=True)
class WorktreeRelease:
    outcome: WorktreeReleaseOutcome
    root: Path | None = None
    branch: str | None = None
    branch_deleted: bool = False
    reasons: tuple[str, ...] = field(default_factory=tuple)
    # Where the work went when a removed worktree still had some. None when it
    # had none, so a caller can tell "nothing to recover" from "recover here".
    snapshot_ref: str | None = None
    # Kept because saving the work needs this repository, which the user has
    # not trusted.
    untrusted_repo_root: Path | None = None


@dataclass(frozen=True)
class WorktreeCleanupState:
    has_uncommitted_changes: bool
    has_untracked_files: bool
    new_commit_count: int | None
    start_commit_missing: bool

    @property
    def is_clean(self) -> bool:
        return (
            not self.has_uncommitted_changes
            and not self.has_untracked_files
            and self.new_commit_count == 0
        )

    @property
    def reasons(self) -> tuple[str, ...]:
        reasons: list[str] = []
        if self.has_uncommitted_changes:
            reasons.append("uncommitted changes")
        if self.has_untracked_files:
            reasons.append("untracked files")
        if self.new_commit_count is None:
            why = (
                "the commit it started from is missing locally"
                if self.start_commit_missing
                else "its commits could not be counted"
            )
            reasons.append(f"its whole checkout ({why})")
        elif self.new_commit_count:
            noun = "commit" if self.new_commit_count == 1 else "commits"
            reasons.append(f"{self.new_commit_count} {noun} added during this session")
        return tuple(reasons)


class WorktreeRepository:
    """The managed worktrees of one git repository.

    Opened against a path inside the repository rather than the repository
    root, because that path decides two things at once: which repository is
    meant, and which subdirectory of a prepared worktree the caller lands in.
    """

    def __init__(
        self, git: GitRepo, base: Path, *, copy_on_write: bool = False
    ) -> None:
        self._git = git
        self._base = base
        self._copy_on_write = copy_on_write

    # GitPython keeps `git cat-file --batch` children alive holding handles into
    # .git until the Repo is closed, which is why closing is the context
    # manager's job rather than each caller's: a caller that forgot would hold
    # those handles past app-server teardown.
    @classmethod
    @contextmanager
    def open(
        cls,
        base: Path,
        *,
        repository_root: Path | None = None,
        trust_store: TrustedFoldersManager | None = None,
        copy_on_write: bool = False,
    ) -> Iterator[WorktreeRepository]:
        git = GitRepo.open(
            base if repository_root is None else repository_root,
            trust_store=trust_store,
            trust_root=repository_root,
        )
        try:
            yield cls(git, base, copy_on_write=copy_on_write)
        finally:
            git.close()

    # Identifies the repository a path belongs to, for a caller telling two
    # repositories apart that has no reason to care whether the path is in one.
    @classmethod
    def bucket_for(cls, base: Path) -> str | None:
        try:
            with cls.open(base) as repository:
                return repository.bucket
        except GitError:
            return None

    @property
    def root(self) -> Path:
        return self._paths.repo_root

    @property
    def repository_counterpart(self) -> Path | None:
        """Where the base sits when mapped onto the main checkout.

        ``linked()`` reports this same mapping for each worktree, preserving the
        subdirectory the caller opened at. The main checkout has no entry there,
        so a caller comparing against both needs this to complete the set.

        None when there is no usable counterpart. It goes through the checks
        ``linked()`` applies rather than resolving the path directly, so a
        symlink that leaves the checkout is refused instead of being reported
        as a position inside it.
        """
        try:
            return _target_cwd(self._paths.repo_root, self._relative_base)
        except WorktreeError:
            return None

    @property
    def repository_mapped_cwd(self) -> Path:
        return self._paths.repo_root / self._relative_base

    @property
    def bucket(self) -> str:
        paths = self._paths
        return managed_bucket_name(paths.repo_root, paths.common_git_dir)

    # Derived on access, not eagerly: _worktree_root enforces containment under
    # WORKTREES_DIR and raises, so callers that only read git metadata must not
    # pay for a check they never needed.
    @property
    def worktree_root(self) -> Path:
        paths = self._paths
        return _worktree_root(paths.repo_root, paths.common_git_dir)

    @property
    def _paths(self) -> RepoPaths:
        return self._git.paths

    @cached_property
    def _relative_base(self) -> Path:
        return self._git.relative_base(self._base)

    def prepare(
        self,
        name: str,
        *,
        branch: str | None = None,
        on_progress: WorktreeProgressCallback | None = None,
        base: RefreshedBase | None = None,
        branch_in_use: Literal["fail", "branch_off"] = "fail",
    ) -> PreparedWorktree:
        """``branch_in_use="branch_off"`` continues a branch git already checks
        out elsewhere from its tip, on a new branch named after the worktree:
        git checks a branch out in one place only.
        """
        _validate_worktree_name(name)
        start_point: str | None = None
        if (
            branch is not None
            and branch_in_use == "branch_off"
            and not (self.worktree_root / name).exists()
            and self._checked_out(branch)
        ):
            # Qualified: a tag of the same name makes the short one ambiguous.
            start_point, branch = f"refs/heads/{branch}", self._unused_branch(name)
        branch = name if branch is None else branch
        self._git.validate_branch(branch)

        paths = self._paths
        target = self.worktree_root / name
        claim = WorktreeClaim(bucket=self.bucket, name=name)
        if claim.has_recovery() and not target.exists():
            raise WorktreeError(
                f"Worktree {name!r} is reserved by a retained session snapshot."
            )

        # mkdir is the atomic claim here for the reason _claim_auto_name gives,
        # and for one more: without it two callers for the same name both write
        # the claim and both run `git worktree add`, and the loser's cleanup
        # deletes the record out from under the winner's live worktree, leaving
        # it unmanaged. Reserving the path first means the loser never gets far
        # enough to clean anything up.
        try:
            target.mkdir(parents=True)
        except FileExistsError:
            managed = ManagedWorktree(
                claim=WorktreeClaim(bucket=self.bucket, name=name)
            )
            pending_hold = managed.hold_for_attachment()
            try:
                _validate_existing_worktree(target, branch, paths.common_git_dir)
                return replace(
                    self._build_prepared(
                        name,
                        branch,
                        target,
                        created=False,
                        branch_created=False,
                        pending_hold=pending_hold,
                    ),
                    continues_branch=True,
                )
            except BaseException:
                if pending_hold is not None:
                    pending_hold.release()
                raise
        except OSError as e:
            raise WorktreeError(
                f"Failed to claim worktree directory {target}: {e}"
            ) from e

        branch_created = not self._git.branch_exists(branch)
        continues_branch = not branch_created
        # A branch only the remote has (a PR's) is continued, not restarted
        # from the default branch under the same name.
        if branch_created and start_point is None:
            start_point = self._git.remote_branch_ref(branch)
            continues_branch = start_point is not None
        record = WorktreeRecord.new(
            name=name,
            branch=branch,
            repo_root=paths.repo_root,
            branch_created=branch_created,
        )
        # Reserved before the add, as the auto path does. Recording after the add
        # would let a crash leave a worktree with no ownership record, which all
        # automatic cleanup must treat as unmanaged.
        self._record_starting_claim(claim, record, target)
        prepared = self._create(
            claim,
            record,
            target,
            branch_created=branch_created,
            start_point=start_point,
            on_progress=on_progress,
            base=base,
        )
        return replace(prepared, continues_branch=continues_branch)

    def prepare_auto(
        self,
        *,
        prompt: str | None = None,
        suggested_name: str | None = None,
        on_progress: WorktreeProgressCallback | None = None,
        base: RefreshedBase | None = None,
    ) -> PreparedWorktree:
        return self._prepare_auto(
            _auto_worktree_name(prompt, suggested_name),
            start_point=None,
            on_progress=on_progress,
            base=base,
        )

    def prepare_fork(self, *, suggested_name: str) -> PreparedWorktree:
        """Create an automatically named worktree from this checkout's HEAD."""
        # ``self._git`` may deliberately be opened at the primary checkout while
        # ``_base`` identifies a linked source worktree. HEAD and dirty state are
        # worktree-local, so inspect the source path in its own right.
        with GitRepo.open(
            self._base,
            trust_store=self._git.trust_store,
            trust_root=self._paths.repo_root,
        ) as source:
            source_head = source.head_commit()
            source_had_uncommitted_changes = source.has_uncommitted_changes()
        return replace(
            self._prepare_auto(
                _auto_worktree_name(None, suggested_name), start_point=source_head
            ),
            source_had_uncommitted_changes=source_had_uncommitted_changes,
        )

    def _prepare_auto(
        self,
        base_name: str,
        *,
        start_point: str | None,
        on_progress: WorktreeProgressCallback | None = None,
        base: RefreshedBase | None = None,
    ) -> PreparedWorktree:
        paths = self._paths
        name, branch, target = self._claim_auto_name(base_name)
        claim = WorktreeClaim(bucket=self.bucket, name=name)
        record = WorktreeRecord.new(
            name=name, branch=branch, repo_root=paths.repo_root, branch_created=True
        )
        self._record_starting_claim(claim, record, target)
        return self._create(
            claim,
            record,
            target,
            branch_created=True,
            start_point=start_point,
            on_progress=on_progress,
            base=base,
        )

    @staticmethod
    def _record_starting_claim(
        claim: WorktreeClaim, record: WorktreeRecord, target: Path
    ) -> None:
        try:
            claim.mark_starting()
            claim.write(record)
        except BaseException:
            claim.delete()
            with suppress(OSError):
                target.rmdir()
            raise

    def status(self) -> GitStatus:
        """This repository's own checkout, off the open this object holds.

        The listing and the status answer about the same repository, and
        opening it is what costs: each open leaves ``git cat-file --batch``
        children holding handles into .git until it is closed. Read together
        they cost one open instead of two.
        """
        return self._git.status()

    def checkouts(self) -> tuple[tuple[Path, str | None], ...]:
        """Every checkout git reports for this repository, and its branch.

        Wider than ``linked()``, which keeps only the managed worktrees a
        session may be moved into. A session can be *sitting* in one that is
        detached, prunable, or fails validation, and such a checkout is absent
        from that listing: asked from it alone, the repository looks as though
        it does not hold the session at all, and the branch reported for it is
        the main checkout's rather than the one the session is on.

        Branch is None for a detached checkout, which is a real answer here
        rather than a missing one.

        Read off the same open as ``linked()``, so a caller needing both pays
        for one repository rather than two. A copy-on-write template is left
        out: nobody works in it, so no session can sit there.
        """
        templates = templates_root()
        return tuple(
            (root, record.branch)
            for record in self._git.records()
            if not (root := record.root.resolve()).is_relative_to(templates)
        )

    def _checked_out(self, branch: str) -> bool:
        return any(record.branch == branch for record in self._git.records())

    def linked(self) -> tuple[LinkedWorktree, ...]:
        paths = self._paths
        # Resolved up front, not inside the loop: a base that escapes the
        # checkout is the caller's error, and reading it lazily would let the
        # per-record except swallow it as "skip this worktree" - or, in a
        # repository with no linked worktrees, never check it at all.
        relative_base = self._relative_base
        records = self._git.records()
        linked: list[LinkedWorktree] = []

        for record in records[1:]:
            if record.branch is None or record.prunable:
                continue
            try:
                _validate_listed_worktree(record.root)
                root = record.root.resolve()
                path = _target_cwd(root, relative_base)
            except WorktreeError:
                continue
            linked.append(
                LinkedWorktree(
                    name=root.name,
                    branch=record.branch,
                    root=root,
                    path=path,
                    repo_root=paths.repo_root,
                )
            )

        return tuple(sorted(linked, key=lambda worktree: str(worktree.path)))

    def refresh_base(
        self, on_progress: WorktreeProgressCallback | None = None
    ) -> RefreshedBase:
        return RefreshedBase(self._base_ref(on_progress))

    def _base_ref(self, on_progress: WorktreeProgressCallback | None) -> str | None:
        """The ref a newly created worktree branch starts from.

        The remote's default branch rather than the invoking checkout's HEAD,
        which is whatever the user happened to have checked out and, for a
        `main` that is rarely pulled, weeks behind.

        None leaves the start point off the `git worktree add` entirely, so a
        repository with no remote keeps git's own default.
        """
        ref = self._git.remote_default_branch_ref()
        if ref is None:
            return None
        remote, _, branch = ref.removeprefix("refs/remotes/").partition("/")
        if on_progress is not None:
            on_progress(WorktreeCreationProgress(WorktreeCreationPhase.FETCHING))
        try:
            self._git.fetch_branch(remote, branch)
        except GitError as e:
            # Offline, or the remote refused. The remote-tracking ref is still
            # a better base than HEAD even when stale, because it advances on
            # any fetch while a local branch only moves when pulled.
            logger.warning("Could not refresh %s before branching: %s", ref, e)
        return ref

    def _create(
        self,
        claim: WorktreeClaim,
        record: WorktreeRecord,
        target: Path,
        *,
        branch_created: bool,
        start_point: str | None = None,
        on_progress: WorktreeProgressCallback | None = None,
        base: RefreshedBase | None = None,
    ) -> PreparedWorktree:
        branch = record.branch
        started = time.monotonic()
        if branch_created and start_point is None:
            start_point = base.ref if base is not None else self._base_ref(on_progress)
        based = time.monotonic()
        if on_progress is not None:
            on_progress(WorktreeCreationProgress(WorktreeCreationPhase.CHECKING_OUT))
        try:
            copy_on_write = self._git.add_worktree(
                target,
                branch,
                branch_created=branch_created,
                start_point=start_point,
                on_checkout_progress=(
                    None
                    if on_progress is None
                    else partial(_report_checkout_progress, on_progress)
                ),
                populate=(
                    partial(populate_from_template, self._git, self.bucket)
                    if self._copy_on_write
                    else None
                ),
            )
        except Exception:
            self._discard_claim(target, branch, branch_created=branch_created)
            raise
        checked_out = time.monotonic()
        try:
            prepared = self._build_prepared(
                record.name, branch, target, created=True, branch_created=branch_created
            )
        except Exception as e:
            if note := self._clean_up_failed_prepare(target, branch, branch_created):
                e.add_note(note)
            raise
        claim.write(record.model_copy(update={"base_commit": prepared.base_commit}))
        _log_create_timings(
            started, based, checked_out, name=record.name, copy_on_write=copy_on_write
        )
        if (
            copy_on_write is not None
            and copy_on_write is not CopyOnWriteOutcome.UNSUPPORTED
        ):
            schedule_template_refresh(
                self._paths.repo_root, self.bucket, self._git.trust_store
            )
        return replace(
            prepared,
            copy_on_write=copy_on_write,
            checkout_ms=int((checked_out - based) * 1000),
        )

    def restore(
        self, claim: WorktreeClaim, recovery: WorktreeRecoveryRecord
    ) -> PreparedWorktree:
        if claim.bucket != self.bucket or claim.name != recovery.name:
            raise WorktreeError(
                "Worktree recovery metadata does not match its repository."
            )

        target = self.worktree_root / claim.name
        try:
            claim.mark_starting()
        except WorktreeRecordError as exc:
            raise WorktreeError(
                f"Worktree restore is already in progress for {target}."
            ) from exc

        reserved = False
        try:
            branch = self._available_recovery_branch(recovery.branch)
            record = WorktreeRecord.new(
                name=claim.name,
                branch=branch,
                repo_root=self._paths.repo_root,
                branch_created=True,
            )
            try:
                target.mkdir(parents=True)
                reserved = True
            except FileExistsError as exc:
                raise WorktreeError(
                    f"Cannot restore occupied worktree path {target}."
                ) from exc
            except OSError as exc:
                raise WorktreeError(
                    f"Failed to reserve worktree path {target}: {exc}"
                ) from exc
            claim.write(record)
        except BaseException:
            claim.finish_starting()
            if reserved:
                with suppress(OSError):
                    target.rmdir()
            raise

        try:
            restored = self._create(
                claim,
                record,
                target,
                branch_created=True,
                start_point=recovery.snapshot_ref,
            )
            return self._uncommit_snapshot(
                claim, record, restored, recovery.snapshot_ref
            )
        except BaseException:
            claim.finish_starting()
            raise

    def _uncommit_snapshot(
        self,
        claim: WorktreeClaim,
        record: WorktreeRecord,
        restored: PreparedWorktree,
        snapshot_ref: str,
    ) -> PreparedWorktree:
        """Put the restored branch back on the snapshot's parent, the commit the
        worktree had checked out, and keep the snapshot's files as uncommitted
        changes.

        The snapshot commit is Vibe's, unsigned, and never meant to be pushed:
        left as the branch tip it blocks pushes to repositories that require
        signed commits. A mixed reset moves only the branch and the index; the
        files stay as the snapshot wrote them, so changes that were staged come
        back unstaged. If HEAD is not the snapshot, the snapshot changes a
        submodule (the reset would drop the gitlink from the index) or the
        reset fails, the worktree is still restored, on the snapshot commit as
        before.
        """
        git = _git_python()
        try:
            with git.repo(restored.root) as repo:
                unhooked = partial(
                    _unhooked,
                    repo,
                    trust_store=self._git.trust_store,
                    trust_root=self._paths.repo_root,
                )
                # Through git, not GitPython's commit objects, which cannot read
                # reftable refs or SHA-256 ids.
                head, *parents = (
                    unhooked().rev_list("--parents", "-n", "1", "HEAD").split()
                )
                snapshot = unhooked().rev_parse(
                    "--verify", f"{snapshot_ref}^{{commit}}"
                )
                if head != snapshot.strip() or len(parents) != 1:
                    raise GitError("HEAD is not the snapshot commit")
                base_commit = parents[0]
                changes = unhooked().diff_tree("-r", "--raw", base_commit, head)
                # Raw lines start ":<old mode> <new mode> ...".
                if any(
                    "160000" in line.lstrip(":").split()[:2]
                    for line in changes.splitlines()
                ):
                    raise GitError("snapshot changes a submodule")
                unhooked().reset("--quiet", "--mixed", base_commit)
        except (
            git.invalid_git_repository_error,
            git.git_command_error,
            GitError,
            ValueError,
        ) as e:
            logger.warning(
                "Restored worktree %s keeps its snapshot commit: %s", restored.root, e
            )
            return restored
        claim.write(record.model_copy(update={"base_commit": base_commit}))
        return replace(restored, base_commit=base_commit)

    def _unused_branch(self, preferred: str) -> str:
        for suffix in range(1, _MAX_AUTO_WORKTREE_ATTEMPTS + 1):
            candidate = preferred if suffix == 1 else f"{preferred}-{suffix}"
            if not self._git.branch_exists(candidate):
                return candidate
        raise WorktreeError(f"Unable to find an unused branch for {preferred!r}.")

    def _available_recovery_branch(self, preferred: str) -> str:
        if not self._git.branch_exists(preferred):
            return preferred
        base = f"{preferred}-restored"
        for suffix in range(1, _MAX_AUTO_WORKTREE_ATTEMPTS + 1):
            candidate = base if suffix == 1 else f"{base}-{suffix}"
            if not self._git.branch_exists(candidate):
                return candidate
        raise WorktreeError(
            f"Unable to find an unused recovery branch for {preferred!r}."
        )

    def _build_prepared(
        self,
        name: str,
        branch: str,
        target: Path,
        *,
        created: bool,
        branch_created: bool,
        pending_hold: PendingSessionHold | None = None,
    ) -> PreparedWorktree:
        # base_commit is the worktree's own HEAD at session start, so cleanup
        # counts only commits added during this session (not commits an attached
        # or reused branch already carried, which the invoking checkout's HEAD
        # would miss).
        return PreparedWorktree(
            name=name,
            branch=branch,
            root=target,
            path=_target_cwd(target, self._relative_base),
            repo_root=self._paths.repo_root,
            base_commit=GitRepo.head_commit_at(target),
            created=created,
            branch_created=branch_created,
            pending_hold=pending_hold,
            trust_store=self._git.trust_store,
        )

    def _claim_auto_name(self, base_name: str) -> tuple[str, str, Path]:
        # mkdir is the atomic claim: git worktree add cannot report *why* it
        # failed (a taken path and an invalid ref both exit 128), so a lost race
        # has to be detected before git runs or it is indistinguishable from a
        # real failure.
        worktree_root = self.worktree_root
        for name in _auto_worktree_candidates(base_name):
            branch = f"{_AUTO_WORKTREE_BRANCH_PREFIX}{name}"
            claim = WorktreeClaim(bucket=self.bucket, name=name)
            if self._git.branch_exists(branch) or claim.has_recovery():
                continue
            target = worktree_root / name
            try:
                target.mkdir(parents=True)
            except FileExistsError:
                continue
            except OSError as e:
                raise WorktreeError(
                    f"Failed to claim worktree directory {target}: {e}"
                ) from e
            return name, branch, target

        raise WorktreeError(
            f"Unable to find an unused worktree name for {base_name!r} after "
            f"{_MAX_AUTO_WORKTREE_ATTEMPTS} attempts."
        )

    def _discard_claim(
        self, target: Path, branch: str, *, branch_created: bool
    ) -> None:
        _delete_record_for(target)
        # rmdir refuses a populated directory, so a partial checkout is never
        # lost, and git's own remove_junk may have removed it already.
        with suppress(OSError):
            target.rmdir()
        # Only a branch this reservation brought into being. A named worktree
        # can ask for a branch that already existed and holds the user's work,
        # and that one has to survive the reservation being discarded.
        if not branch_created:
            return
        # `worktree add -b` creates the branch before it validates the path, so
        # a failed add leaves it behind. _claim_auto_name would then skip this
        # name for every later call, walking the suffix chain until it reports
        # exhaustion instead of the real failure.
        #
        # A safe delete rather than a forced one: the branch this call created
        # still points at HEAD, so it goes, while a racing branch carrying
        # commits is refused. That is a partial guard, not a full one -- a
        # branch someone else created at HEAD between the branch_exists check
        # and the add is merged too, so it is deleted (recoverable from the
        # reflog). Proving ownership would mean leaving the branch and burning
        # the name on every failure, which costs more than the race it closes.
        with suppress(GitError):
            self._git.delete_branch(branch)

    def _clean_up_failed_prepare(
        self, target: Path, branch: str, branch_created: bool
    ) -> str | None:
        _delete_record_for(target)
        try:
            self._git.remove_worktree(target)
            if branch_created:
                self._git.delete_branch(branch, force=True)
        except GitError as e:
            return (
                f"Failed to clean up worktree {target.name!r} after prepare "
                f"failure: {e}"
            )
        return None


@dataclass(frozen=True)
class ManagedWorktree:
    """A worktree Vibe created, addressed by a path inside it.

    Wraps the claim so holding, releasing and removing all go through one
    value. `at` returning None is the whole "is this one of ours?" question: an
    unmanaged directory has no claim, and each caller decides what that means
    rather than having a silent no-op decide for it.
    """

    claim: WorktreeClaim

    # Deliberately not conditioned on the record existing: the CLI deletes the
    # record with forget() and only then drops its holder, and that second call
    # still has to find the claim to clean up after itself.
    @classmethod
    def at(cls, cwd: Path) -> ManagedWorktree | None:
        claim = WorktreeClaim.locate(cwd)
        return None if claim is None else cls(claim=claim)

    @property
    def name(self) -> str:
        return self.claim.name

    @property
    def root(self) -> Path:
        return WORKTREES_DIR.path.resolve() / self.claim.bucket / self.claim.name

    def retained_repository_mapping(
        self, cwd: Path
    ) -> RetainedRepositoryMapping | None:
        recovery = self.claim.read_recovery()
        if recovery is None:
            return None
        try:
            relative = cwd.expanduser().resolve().relative_to(self.root.resolve())
            root = recovery.repo_root.expanduser().resolve()
            return RetainedRepositoryMapping(root=root, cwd=root / relative)
        except (OSError, RuntimeError, ValueError):
            return None

    def hold_for_attachment(self) -> PendingSessionHold | None:
        """Prevent pruning until a resolved worktree gains its session holder."""
        holder_id = f"attach-{uuid4().hex}"
        with worktree_prune_lock():
            if self.claim.read() is None:
                return None
            try:
                self.claim.add_holder(holder_id)
            except WorktreeRemovalRunningError as exc:
                raise WorktreeBeingRemovedError(
                    f"Worktree {self.root} is being removed."
                ) from exc
            except WorktreeRecordError as exc:
                raise WorktreeError(f"Worktree {self.root}: {exc}") from exc
        return PendingSessionHold(claim=self.claim, holder_id=holder_id)

    def hold(
        self,
        session_id: str,
        pending_hold: PendingSessionHold | None = None,
        session_dir: Path | None = None,
    ) -> None:
        if pending_hold is not None and pending_hold.claim != self.claim:
            pending_hold.release()
            raise WorktreeError("Pending session hold does not match the session cwd")
        # A directory under the managed root with no record is not ours to
        # hold: either it is someone else's, or the claim is already released.
        if self.claim.read() is None:
            if pending_hold is not None:
                pending_hold.release()
            return
        try:
            try:
                self.claim.add_holder(session_id)
            except WorktreeRemovalRunningError as exc:
                raise WorktreeBeingRemovedError(
                    f"Worktree {self.root} is being removed."
                ) from exc
            except WorktreeRecordError as exc:
                raise WorktreeError(f"Worktree {self.root}: {exc}") from exc
        finally:
            if pending_hold is not None:
                pending_hold.release()
        try:
            self._join(session_dir)
        except BaseException:
            self.claim.remove_holder(session_id)
            raise
        finally:
            self.claim.finish_starting()

    def _join(self, session_dir: Path | None) -> None:
        with self.claim.locked():
            record = self.claim.read()
            if record is None:
                return
            already_joined = session_dir is None or session_dir in record.session_dirs
            if already_joined and record.ever_held and not record.reap_requested:
                return
            update: dict[str, Any] = {"ever_held": True, "reap_requested": False}
            if session_dir is not None:
                update["session_dirs"] = {*record.session_dirs, session_dir}
            self.claim.write(record.model_copy(update=update))

    def release_holder(self, session_id: str) -> None:
        self.claim.remove_holder(session_id)

    def holders(self) -> frozenset[str]:
        return self.claim.holders()

    def marked_unremovable(
        self, trust_store: TrustedFoldersManager, *, allow_empty_broken: bool = False
    ) -> bool:
        """Whether cleanup already reported it cannot remove this worktree, and
        neither its checkout nor the trust of the repository it waits on
        changed since: retrying would fail and log the same way again.
        """
        mark = self.claim.read_unremovable()
        if mark is None or mark.signature != _checkout_signature(self):
            return False
        if mark.untrusted_repo_root is None:
            return not (allow_empty_broken and _is_empty_or_git_file_only(self.root))
        return trust_store.is_trusted(mark.untrusted_repo_root) is not True

    def marked_broken(self) -> bool:
        mark = self.claim.read_unremovable()
        return (
            mark is not None
            and mark.untrusted_repo_root is None
            and mark.signature == _checkout_signature(self)
        )

    def mark_broken(self, error: BrokenCheckoutError) -> None:
        self._mark_unremovable(untrusted_repo_root=None)
        logger.warning(
            "Skipping worktree %s until it changes: its checkout is broken (%s)",
            self.root,
            error,
        )

    def mark_untrusted(self, repo_root: Path) -> None:
        """Skip this worktree in every process until ``repo_root`` is
        trusted, or its checkout or the repository's own config files change.
        Logs nothing: the release already warned, naming the repository to
        trust.
        """
        self._mark_unremovable(untrusted_repo_root=repo_root)

    def _mark_unremovable(self, *, untrusted_repo_root: Path | None) -> None:
        mark = UnremovableMark(
            signature=_checkout_signature(self), untrusted_repo_root=untrusted_repo_root
        )
        # Unwritable, it only costs a retry.
        with suppress(OSError):
            self.claim.write_unremovable(mark)

    @classmethod
    def prune(
        cls,
        limit: int,
        session_finished: Callable[[Path], bool] | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
        unattached_finished: Callable[[Path], bool] | None = None,
    ) -> int:
        """Snapshot and remove the oldest inactive managed worktrees over the limit.

        Worktrees whose sessions are all finished do not count: the cleanup
        worker reaps them. The prune lock, which every session start needs,
        covers only choosing a worktree and taking its removal marker; the
        slow snapshot and removal run outside it.
        """
        trust_store = trust_store or trusted_folders_manager.for_session()
        if limit < 0:
            raise ValueError("limit must be non-negative")

        with worktree_prune_lock():
            cls._reclaim_abandoned_reservations()
        kept: set[WorktreeClaim] = set()
        removed = 0
        while True:
            with cls._claimed_next_to_prune(
                limit,
                session_finished,
                kept,
                trust_store,
                unattached_finished=unattached_finished,
            ) as chosen:
                if chosen is None:
                    break
                record, managed = chosen
                try:
                    release = managed._release_while_removing(
                        record, snapshot_before_removal=True, trust_store=trust_store
                    )
                except BrokenCheckoutError as exc:
                    managed.mark_broken(exc)
                    kept.add(managed.claim)
                    continue
                except (GitError, OSError) as exc:
                    _log_kept_by_prune(managed.claim, exc)
                    kept.add(managed.claim)
                    continue
            if release.outcome is WorktreeReleaseOutcome.REMOVED:
                removed += 1
            elif release.outcome is not WorktreeReleaseOutcome.NOT_FOUND:
                if release.untrusted_repo_root is not None:
                    managed.mark_untrusted(release.untrusted_repo_root)
                kept.add(managed.claim)
        cls.empty_trash()
        return removed

    @classmethod
    @contextmanager
    def _claimed_next_to_prune(
        cls,
        limit: int,
        session_finished: Callable[[Path], bool] | None,
        kept: set[WorktreeClaim],
        trust_store: TrustedFoldersManager,
        *,
        unattached_finished: Callable[[Path], bool] | None = None,
    ) -> Iterator[tuple[WorktreeRecord, ManagedWorktree] | None]:
        """The oldest worktree over the limit, its removal marker held until exit.

        A worktree another removal already claimed is neither counted nor
        chosen, so concurrent prunes never go below the limit.
        """
        with ExitStack() as removal:
            with worktree_prune_lock():
                chosen = cls._choose_next_to_prune(
                    limit,
                    session_finished,
                    kept,
                    removal,
                    trust_store,
                    unattached_finished=unattached_finished,
                )
            yield chosen

    @classmethod
    def _choose_next_to_prune(
        cls,
        limit: int,
        session_finished: Callable[[Path], bool] | None,
        kept: set[WorktreeClaim],
        removal: ExitStack,
        trust_store: TrustedFoldersManager,
        *,
        unattached_finished: Callable[[Path], bool] | None = None,
    ) -> tuple[WorktreeRecord, ManagedWorktree] | None:
        claimed = sorted(
            (
                (record, claim)
                for claim in WorktreeClaim.all()
                if (record := claim.read()) is not None
                and record.base_commit is not None
                and not (
                    session_finished is not None
                    and _all_finished(
                        claim,
                        record,
                        session_finished,
                        unattached_finished=unattached_finished,
                    )
                )
                and not claim.is_removing()
            ),
            key=lambda item: (item[0].claimed_at, item[1].bucket, item[1].name),
        )
        if len(claimed) <= limit:
            return None
        for record, claim in claimed:
            if claim in kept or claim.is_starting():
                continue
            managed = cls(claim=claim)
            if managed.marked_unremovable(trust_store):
                continue
            try:
                acquired = removal.enter_context(claim.removing())
            except OSError as exc:
                _log_kept_by_prune(claim, exc)
                acquired = False
            if acquired:
                return record, managed
            kept.add(claim)
        return None

    @staticmethod
    def empty_trash() -> None:
        """Delete what removals moved aside, including what an earlier one left.

        Also the templates of repositories that no longer have a managed
        worktree: each holds a full checkout that only its worktrees use.
        """
        evict_unused_templates({claim.bucket for claim in WorktreeClaim.all()})
        trash = WorktreeClaim.trash_root()
        try:
            entries = tuple(trash.iterdir())
        except OSError:
            return
        for entry in entries:
            _delete_trash_entry(entry)

    @classmethod
    def _reclaim_abandoned_reservations(cls) -> None:
        for claim in WorktreeClaim.all():
            record = claim.read()
            if (
                record is None
                or record.base_commit is not None
                or claim.is_starting()
                or claim.holders()
            ):
                continue
            target = cls(claim=claim).root
            try:
                if target.is_symlink() or (target.exists() and not target.is_dir()):
                    continue
            except OSError:
                continue
            if (target / ".git").is_file():
                try:
                    base_commit = GitRepo.head_commit_at(target)
                except GitError:
                    continue
                claim.write(record.model_copy(update={"base_commit": base_commit}))
                continue
            try:
                is_empty = not target.exists() or not any(target.iterdir())
            except OSError:
                continue
            if not is_empty:
                continue
            claim.delete()
            with suppress(OSError):
                target.rmdir()
            if record.branch_created:
                try:
                    with GitRepo.open(record.repo_root) as git:
                        with suppress(GitError):
                            git.delete_branch(record.branch)
                except GitError:
                    pass

    # For a caller that removed the worktree itself, like the CLI's interactive
    # exit cleanup. Leaving the record behind would keep a claim for a directory
    # that no longer exists.
    def forget(self) -> None:
        self.claim.delete()

    def release(
        self,
        session_id: str | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> WorktreeRelease:
        trust_store = trust_store or trusted_folders_manager.for_session()
        record = self.claim.read()
        if record is None:
            if (
                session_id is None
                and (recovery := self.claim.read_recovery()) is not None
            ):
                self._discard_retained_snapshot(recovery, trust_store=trust_store)
                return WorktreeRelease(
                    WorktreeReleaseOutcome.REMOVED, branch=recovery.branch
                )
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
        if self.root.is_dir() and self.claim.is_starting():
            return WorktreeRelease(
                WorktreeReleaseOutcome.KEPT_IN_USE, branch=record.branch
            )

        # None means the caller never held it - a delete arriving after the
        # session already closed. Every other holder still has to be gone.
        if session_id is not None:
            self.claim.remove_holder(session_id)
        if remaining := self.claim.holders():
            logger.debug(
                "Keeping worktree %s: still held by %d session(s)",
                self.claim.name,
                len(remaining),
            )
            return WorktreeRelease(
                WorktreeReleaseOutcome.KEPT_IN_USE, branch=record.branch
            )

        return self._release_unheld(
            record, trust_store=trust_store, allow_empty_broken_removal=True
        )

    def probe_release(
        self,
        session_id: str | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> WorktreeRelease:
        """The outcome a release would have, with no side effect at all.

        The exit prompt's progress line asks before it commits, like Python's
        inspect-then-remove: "removed" here means a removal now would succeed,
        not that anything was removed. Holders are discounted, never released.
        """
        trust_store = trust_store or trusted_folders_manager.for_session()
        record = self.claim.read()
        if record is None:
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
        root = self.root
        if not root.is_dir():
            return WorktreeRelease(WorktreeReleaseOutcome.NOT_FOUND)
        if record.base_commit is None:
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
        others = self.claim.holders_excluding(session_id)
        if self.claim.is_starting() or others:
            logger.debug(
                "Worktree %s would be kept: held by %d other session(s)",
                self.claim.name,
                len(others),
            )
            return WorktreeRelease(
                WorktreeReleaseOutcome.KEPT_IN_USE, branch=record.branch
            )
        prepared = PreparedWorktree(
            name=self.claim.name,
            branch=record.branch,
            root=root,
            path=root,
            repo_root=record.repo_root,
            base_commit=record.base_commit,
            created=True,
            branch_created=record.branch_created,
            trust_store=trust_store,
        )
        try:
            state: WorktreeCleanupState | None = prepared.inspect_for_cleanup()
        except BrokenCheckoutError:
            if not (
                _is_safe_managed_dir(self.claim, root)
                and _is_empty_or_git_file_only(root)
            ):
                raise
            state = None
        if state is not None and not state.is_clean:
            return WorktreeRelease(
                WorktreeReleaseOutcome.KEPT_DIRTY,
                root=root,
                branch=record.branch,
                reasons=state.reasons,
            )
        return WorktreeRelease(
            WorktreeReleaseOutcome.REMOVED, root=root, branch=record.branch
        )

    def force_release(
        self,
        session_id: str | None = None,
        delete_branch: bool | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> WorktreeRelease:
        """Remove a managed worktree the caller confirmed discarding.

        Like the retention prune, but with no snapshot: the caller saw the
        dirty state and chose to drop the work anyway. The branch goes with
        the worktree when Vibe created it, unless the caller answered the
        attached-branch question differently.
        """
        trust_store = trust_store or trusted_folders_manager.for_session()
        record = self.claim.read()
        if record is None:
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
        # A crashed start leaves a live starting marker and no checkout.
        if not self.root.is_dir() and self.claim.is_starting():
            self.claim.delete()
            return WorktreeRelease(WorktreeReleaseOutcome.NOT_FOUND)
        with self.claim.removing(excluding=session_id) as acquired:
            if not acquired:
                return WorktreeRelease(
                    WorktreeReleaseOutcome.KEPT_IN_USE, branch=record.branch
                )
            current = self.claim.read()
            if current is None or current.claimed_at != record.claimed_at:
                return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
            return self._force_remove(
                current, delete_branch=delete_branch, trust_store=trust_store
            )

    def _force_remove(
        self,
        record: WorktreeRecord,
        *,
        delete_branch: bool | None,
        trust_store: TrustedFoldersManager | None = None,
    ) -> WorktreeRelease:
        root = self.root
        if not root.is_dir():
            self.claim.delete()
            return WorktreeRelease(WorktreeReleaseOutcome.NOT_FOUND)
        if record.base_commit is None:
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
        prepared = PreparedWorktree(
            name=self.claim.name,
            branch=record.branch,
            root=root,
            path=root,
            repo_root=record.repo_root,
            base_commit=record.base_commit,
            created=True,
            branch_created=record.branch_created,
            trust_store=trust_store,
        )
        resolved_delete_branch = (
            record.branch_created if delete_branch is None else delete_branch
        )
        prepared.remove(delete_branch=resolved_delete_branch)
        self.claim.delete()
        return WorktreeRelease(
            WorktreeReleaseOutcome.REMOVED,
            root=root,
            branch=record.branch,
            branch_deleted=resolved_delete_branch,
        )

    def is_reap_candidate(self, record: WorktreeRecord) -> bool:
        return _reap_candidate(self.claim, record)

    @classmethod
    def reap_candidates(cls) -> tuple[ManagedWorktree, ...]:
        now_s = time.time()
        return tuple(
            cls(claim=claim)
            for claim in WorktreeClaim.all()
            if (record := claim.read()) is not None
            and _reap_candidate(claim, record, now_s=now_s)
        )

    def reap_if_finished(
        self,
        session_finished: Callable[[Path], bool],
        *,
        trust_store: TrustedFoldersManager | None = None,
        unattached_finished: Callable[[Path], bool] | None = None,
    ) -> WorktreeRelease | None:
        """Snapshot and remove this worktree once every session that worked in
        it is finished, which the caller reads from each session's saved state.
        None when one of them is not.
        """
        trust_store = trust_store or trusted_folders_manager.for_session()
        record = self.claim.read()
        if record is None or not _all_finished(
            self.claim,
            record,
            session_finished,
            unattached_finished=unattached_finished,
        ):
            return None
        if self.claim.is_starting() or self.claim.holders():
            return WorktreeRelease(
                WorktreeReleaseOutcome.KEPT_IN_USE, branch=record.branch
            )
        return self._release_unheld(
            record,
            snapshot_before_removal=True,
            session_finished=session_finished,
            unattached_finished=unattached_finished,
            trust_store=trust_store,
            allow_empty_broken_removal=True,
        )

    def forget_orphaned_recovery(self) -> bool:
        """Drop the recovery record of a removed worktree once no session it
        names is left to restore it, freeing the name. The snapshot ref
        stays: it is the work's only trace. False when there is no such
        record, or a session it names still exists.
        """
        with worktree_prune_lock():
            if self.claim.read() is not None:
                return False
            recovery = self.claim.read_recovery()
            if recovery is None or not recovery.orphaned():
                return False
            self.claim.delete_recovery()
        logger.info(
            "Freed worktree name %s: no session is left to restore it. Its "
            "work stays at %s in %s",
            self.claim.name,
            recovery.snapshot_ref,
            recovery.repo_root,
        )
        return True

    def _discard_retained_snapshot(
        self,
        recovery: WorktreeRecoveryRecord,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> None:
        self.claim.delete_recovery()
        git = _git_python(recovery.repo_root)
        try:
            with git.repo(recovery.repo_root) as repository:
                _unhooked(
                    repository, trust_store=trust_store, trust_root=recovery.repo_root
                ).update_ref("-d", recovery.snapshot_ref)
        except (
            git.invalid_git_repository_error,
            git.no_such_path_error,
            git.git_command_error,
            GitError,
        ) as exc:
            logger.warning(
                "Failed to delete retained snapshot %s: %s", recovery.snapshot_ref, exc
            )

    def restore(
        self, cwd: Path, *, trust_store: TrustedFoldersManager | None = None
    ) -> bool:
        requested = cwd.expanduser().resolve()
        root = self.root
        try:
            requested.relative_to(root)
        except ValueError as exc:
            raise WorktreeError(
                f"Path {requested} is outside worktree {root}."
            ) from exc

        with self._prune_lock_once_not_removing():
            return self._restore_locked(requested, root, trust_store=trust_store)

    @contextmanager
    def _prune_lock_once_not_removing(self) -> Iterator[None]:
        """The prune lock, taken once no removal of this worktree is running.

        A prune holds the removal marker, not the lock, while it snapshots, so
        a restore of that one worktree waits for it and no other.
        """
        while True:
            if not self.claim.is_removing():
                with worktree_prune_lock():
                    if not self.claim.is_removing():
                        yield
                        return
            time.sleep(_REMOVAL_POLL_SECONDS)

    def _restore_locked(
        self,
        requested: Path,
        root: Path,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> bool:
        recovery = self.claim.read_recovery()
        if recovery is None:
            return False
        if self.claim.is_starting():
            raise WorktreeError(f"Worktree restore is already in progress for {root}.")

        # A restore interrupted between mkdir and recording its claim can leave
        # only the empty path reservation behind. Remove that reservation so
        # recovery can be retried, while failing closed for occupied paths.
        try:
            if not root.is_symlink() and root.is_dir() and not any(root.iterdir()):
                root.rmdir()
        except OSError as exc:
            raise WorktreeError(
                f"Cannot restore occupied worktree path {root}."
            ) from exc

        if root.exists():
            record = self.claim.read()
            if record is None or record.base_commit is None:
                raise WorktreeError(f"Cannot restore occupied worktree path {root}.")
            with WorktreeRepository.open(
                record.repo_root, trust_store=trust_store
            ) as repository:
                _validate_existing_worktree(
                    root, record.branch, repository._paths.common_git_dir
                )
            _ensure_saved_directory(requested)
            self.claim.delete_recovery()
            return False

        stale = self.claim.read()
        if stale is not None and stale.moved_checkout_admin is not None:
            _forget_checkout(
                stale.moved_checkout_admin,
                stale.repo_root,
                stale.branch if stale.branch_created else None,
                trust_store=trust_store,
            )
            self.claim.delete()

        with WorktreeRepository.open(
            recovery.repo_root, trust_store=trust_store
        ) as repository:
            repository.restore(self.claim, recovery)
        try:
            _ensure_saved_directory(requested)
            self.claim.delete_recovery()
        except BaseException:
            self.claim.finish_starting()
            raise
        logger.info(
            "Restored retained worktree %s from %s", root, recovery.snapshot_ref
        )
        return True

    def _release_unheld(
        self,
        record: WorktreeRecord,
        *,
        snapshot_before_removal: bool = False,
        trust_store: TrustedFoldersManager | None = None,
        session_finished: Callable[[Path], bool] | None = None,
        unattached_finished: Callable[[Path], bool] | None = None,
        allow_empty_broken_removal: bool = False,
    ) -> WorktreeRelease:
        if not self.root.is_dir() and self.claim.is_starting():
            self.claim.delete()
            return WorktreeRelease(WorktreeReleaseOutcome.NOT_FOUND)
        with self.claim.removing() as acquired:
            if not acquired:
                return WorktreeRelease(
                    WorktreeReleaseOutcome.KEPT_IN_USE, branch=record.branch
                )
            return self._release_while_removing(
                record,
                snapshot_before_removal=snapshot_before_removal,
                session_finished=session_finished,
                unattached_finished=unattached_finished,
                trust_store=trust_store,
                allow_empty_broken_removal=allow_empty_broken_removal,
            )

    def _release_while_removing(
        self,
        record: WorktreeRecord,
        *,
        snapshot_before_removal: bool,
        trust_store: TrustedFoldersManager | None = None,
        session_finished: Callable[[Path], bool] | None = None,
        unattached_finished: Callable[[Path], bool] | None = None,
        allow_empty_broken_removal: bool = False,
    ) -> WorktreeRelease:
        current = self.claim.read()
        if current is None or current.claimed_at != record.claimed_at:
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
        if session_finished is not None and not _all_finished(
            self.claim,
            current,
            session_finished,
            unattached_finished=unattached_finished,
        ):
            return WorktreeRelease(
                WorktreeReleaseOutcome.KEPT_CANCELLED, branch=current.branch
            )
        return self._remove_unheld(
            current,
            snapshot_before_removal=snapshot_before_removal,
            session_finished=session_finished,
            unattached_finished=unattached_finished,
            trust_store=trust_store,
            allow_empty_broken_removal=allow_empty_broken_removal,
        )

    def _remove_unheld(
        self,
        record: WorktreeRecord,
        *,
        snapshot_before_removal: bool,
        trust_store: TrustedFoldersManager | None = None,
        session_finished: Callable[[Path], bool] | None,
        unattached_finished: Callable[[Path], bool] | None = None,
        allow_empty_broken_removal: bool = False,
    ) -> WorktreeRelease:
        root = self.root
        if not root.is_dir():
            if record.moved_checkout_admin is not None:
                _forget_checkout(
                    record.moved_checkout_admin,
                    record.repo_root,
                    record.branch if record.branch_created else None,
                    trust_store=trust_store,
                )
            self.claim.delete()
            return WorktreeRelease(WorktreeReleaseOutcome.NOT_FOUND)

        if record.base_commit is None:
            # The claim never became a worktree, or the second record write was
            # lost. Either way there is no baseline to judge cleanliness
            # against, so leave it rather than guess.
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)

        prepared = PreparedWorktree(
            name=self.claim.name,
            branch=record.branch,
            root=root,
            path=root,
            repo_root=record.repo_root,
            base_commit=record.base_commit,
            created=True,
            branch_created=record.branch_created,
            trust_store=trust_store,
        )
        try:
            state = prepared.inspect_for_cleanup()
        except BrokenCheckoutError:
            removed = self._try_remove_empty_broken(
                record,
                allow_empty_broken_removal=allow_empty_broken_removal,
                session_finished=session_finished,
                unattached_finished=unattached_finished,
                trust_store=trust_store,
            )
            if removed is not None:
                return removed
            raise
        snapshot: str | None = None
        if snapshot_before_removal or not state.is_clean:
            # Work left behind is a reason to save it, not a reason to keep the
            # directory. Keeping was safe and unbounded: a session deleted after
            # writing one uncommitted file left a worktree nothing would ever
            # collect, and dogfooding grew a pile of them. So the removal is
            # made recoverable instead, and only a snapshot that will not
            # write is still worth stopping for.
            try:
                snapshot = prepared.snapshot()
            except (WorktreeError, OSError) as exc:
                untrusted = isinstance(exc, UntrustedSnapshotError)
                logger.warning(
                    "Keeping worktree %s on branch %s: %s could not be saved (%s)%s",
                    root,
                    record.branch,
                    ", ".join(state.reasons) or "its current state",
                    exc,
                    f" Trust {record.repo_root} to let Vibe clean it up."
                    if untrusted
                    else "",
                )
                return WorktreeRelease(
                    WorktreeReleaseOutcome.KEPT_DIRTY,
                    root=root,
                    branch=record.branch,
                    reasons=state.reasons,
                    untrusted_repo_root=record.repo_root if untrusted else None,
                )

        # The snapshot is slow, so a session may have been unarchived meanwhile.
        if session_finished is not None:
            current = self.claim.read()
            if current is None or not _all_finished(
                self.claim,
                current,
                session_finished,
                unattached_finished=unattached_finished,
            ):
                return WorktreeRelease(
                    WorktreeReleaseOutcome.KEPT_CANCELLED,
                    root=root,
                    branch=record.branch,
                )

        # Stale unattached reaps leave only the snapshot ref and log line: an
        # empty-session_dirs recovery record is never orphaned and would pin
        # the name and bucket forever.
        unattached_reap = (
            session_finished is not None
            and not record.session_dirs
            and not record.reap_requested
        )
        recovery = (
            WorktreeRecoveryRecord.new(record, snapshot_ref=snapshot)
            if snapshot_before_removal
            and snapshot is not None
            and not unattached_reap
            and _a_session_can_restore(record)
            else None
        )
        if recovery is not None:
            self.claim.write_recovery(recovery)
        record_path = self.claim.directory / RECORD_FILENAME
        try:
            record_stat = record_path.stat()
            record_times: tuple[int, int] | None = (
                record_stat.st_atime_ns,
                record_stat.st_mtime_ns,
            )
        except OSError:
            record_times = None
        # A rename is all or nothing, so the worktree is either whole or gone,
        # never half-deleted for a retry to snapshot over the first snapshot.
        try:
            admin = _checkout_admin_dir(root)
            self.claim.write(record.model_copy(update={"moved_checkout_admin": admin}))
            trash = _move_to_trash(self.claim, root)
        except BaseException:
            self.claim.write(record)
            if record_times is not None:
                with suppress(OSError):
                    os.utime(record_path, ns=record_times)
            if recovery is not None:
                self.claim.delete_recovery()
            raise
        _forget_checkout(
            admin,
            prepared.repo_root,
            prepared.branch if prepared.branch_created else None,
            trust_store=prepared.trust_store,
        )
        self.claim.delete()
        _delete_trash_entry(trash)
        if snapshot is not None:
            # At INFO with the command spelled out, because this is the only
            # trace of the work left and a ref nobody can name is not a way
            # back. `git branch -D` above orphans any commits the session made;
            # the ref is what keeps them reachable.
            logger.info(
                "Removed worktree %s after saving %s. Recover it with: "
                "git -C %s switch -c %s %s; then, to uncommit the snapshot: "
                # Unlike `reset HEAD~1`, moves only that branch, and only if it
                # is still at the snapshot, so it is safe after a failed switch.
                "git -C %s update-ref refs/heads/%s %s~1 %s",
                root,
                ", ".join(state.reasons) or "its current state",
                record.repo_root,
                self.claim.name,
                snapshot,
                record.repo_root,
                self.claim.name,
                snapshot,
                snapshot,
            )
        return WorktreeRelease(
            WorktreeReleaseOutcome.REMOVED,
            root=root,
            branch=record.branch,
            branch_deleted=record.branch_created,
            snapshot_ref=snapshot,
        )

    def remove_broken(
        self,
        *,
        session_finished: Callable[[Path], bool] | None = None,
        trust_store: TrustedFoldersManager | None = None,
        delete_trash: bool = True,
    ) -> WorktreeRelease:
        trust_store = trust_store or trusted_folders_manager.for_session()
        record = self.claim.read()
        if record is None:
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
        if self.claim.is_starting():
            if not os.path.lexists(self.root):
                self.claim.delete()
                return WorktreeRelease(WorktreeReleaseOutcome.NOT_FOUND)
            return WorktreeRelease(
                WorktreeReleaseOutcome.KEPT_IN_USE, branch=record.branch
            )
        with self.claim.removing() as acquired:
            if not acquired:
                return WorktreeRelease(
                    WorktreeReleaseOutcome.KEPT_IN_USE, branch=record.branch
                )
            return self._remove_broken_while_removing(
                record,
                session_finished=session_finished,
                trust_store=trust_store,
                delete_trash=delete_trash,
            )

    def _remove_broken_while_removing(
        self,
        record: WorktreeRecord,
        *,
        session_finished: Callable[[Path], bool] | None,
        trust_store: TrustedFoldersManager,
        delete_trash: bool,
    ) -> WorktreeRelease:
        current = self.claim.read()
        if current is None or current.claimed_at != record.claimed_at:
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
        if session_finished is not None and any(
            not session_finished(folder) for folder in current.session_dirs
        ):
            return WorktreeRelease(
                WorktreeReleaseOutcome.KEPT_CANCELLED, branch=current.branch
            )
        root = self.root
        if not os.path.lexists(root):
            missing = self._drop_missing_broken_checkout(
                current, trust_store=trust_store
            )
            if missing is not None:
                return missing
        if current.base_commit is None or not _is_safe_managed_dir(self.claim, root):
            return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
        prepared = PreparedWorktree(
            name=self.claim.name,
            branch=current.branch,
            root=root,
            path=root,
            repo_root=current.repo_root,
            base_commit=current.base_commit,
            created=True,
            branch_created=current.branch_created,
            trust_store=trust_store,
        )
        try:
            prepared.inspect_for_cleanup()
        except BrokenCheckoutError:
            pass
        else:
            self.claim.clear_unremovable()
            return WorktreeRelease(
                WorktreeReleaseOutcome.KEPT_CANCELLED, root=root, branch=current.branch
            )
        removed = self._remove_broken_unheld(
            current,
            require_empty=False,
            session_finished=session_finished,
            trust_store=trust_store,
            delete_trash=delete_trash,
        )
        return removed or WorktreeRelease(
            WorktreeReleaseOutcome.KEPT_UNMANAGED, branch=current.branch
        )

    def _drop_missing_broken_checkout(
        self, record: WorktreeRecord, *, trust_store: TrustedFoldersManager
    ) -> WorktreeRelease | None:
        root = self.root
        with worktree_prune_lock():
            latest = self.claim.read()
            if latest is None or latest.claimed_at != record.claimed_at:
                return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
            if os.path.lexists(root):
                return None
            _remove_matched_admin_dirs(
                _find_broken_admin_dirs(latest.repo_root, root, trust_store=trust_store)
            )
            self.claim.delete()
            return WorktreeRelease(WorktreeReleaseOutcome.NOT_FOUND)

    def _try_remove_empty_broken(
        self,
        record: WorktreeRecord,
        *,
        allow_empty_broken_removal: bool,
        session_finished: Callable[[Path], bool] | None,
        unattached_finished: Callable[[Path], bool] | None,
        trust_store: TrustedFoldersManager | None,
    ) -> WorktreeRelease | None:
        if not allow_empty_broken_removal or not _is_empty_or_git_file_only(self.root):
            return None
        return self._remove_broken_unheld(
            record,
            require_empty=True,
            session_finished=session_finished,
            unattached_finished=unattached_finished,
            trust_store=trust_store,
        )

    def _remove_broken_unheld(
        self,
        record: WorktreeRecord,
        *,
        require_empty: bool,
        session_finished: Callable[[Path], bool] | None = None,
        unattached_finished: Callable[[Path], bool] | None = None,
        trust_store: TrustedFoldersManager | None = None,
        delete_trash: bool = True,
    ) -> WorktreeRelease | None:
        root = self.root
        with worktree_prune_lock():
            latest = self.claim.read()
            if latest is None or latest.claimed_at != record.claimed_at:
                return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
            if session_finished is not None and (
                not _all_finished(
                    self.claim,
                    latest,
                    session_finished,
                    unattached_finished=unattached_finished,
                )
                if require_empty
                else any(not session_finished(folder) for folder in latest.session_dirs)
            ):
                return WorktreeRelease(
                    WorktreeReleaseOutcome.KEPT_CANCELLED, branch=latest.branch
                )
            if os.path.lexists(root) and not _is_safe_managed_dir(self.claim, root):
                return WorktreeRelease(WorktreeReleaseOutcome.KEPT_UNMANAGED)
            if (
                require_empty
                and os.path.lexists(root)
                and not _is_empty_or_git_file_only(root)
            ):
                return None
            admin_targets = _find_broken_admin_dirs(
                latest.repo_root, root, trust_store=trust_store
            )
            try:
                trash = _move_to_trash(self.claim, root)
            except FileNotFoundError:
                _remove_matched_admin_dirs(admin_targets)
                self.claim.delete()
                return WorktreeRelease(WorktreeReleaseOutcome.NOT_FOUND)
            _remove_matched_admin_dirs(admin_targets)
            self.claim.delete()
        if delete_trash:
            _delete_trash_entry(trash)
        logger.info("Removed broken worktree %s", root)
        return WorktreeRelease(
            WorktreeReleaseOutcome.REMOVED,
            root=root,
            branch=latest.branch,
            branch_deleted=False,
        )


def access_roots_at(cwd: Path, roots: Iterable[Path]) -> tuple[Path, ...]:
    """``roots`` seen from ``cwd``: each in its own checkout, or in the managed worktree at ``cwd`` made from it."""
    here = cwd.resolve()
    managed = ManagedWorktree.at(here)
    record = None if managed is None else managed.claim.read()
    source = None if record is None else Path(record.repo_root).resolve()
    seen: list[Path] = []
    for root in roots:
        checkout_root = _in_its_checkout(root.resolve())
        if (
            managed is None
            or source is None
            or not checkout_root.is_relative_to(source)
        ):
            seen.append(checkout_root)
            continue
        # Its edits would land beside the worktree's: the worktree's copy, if it has one.
        copy = managed.root / checkout_root.relative_to(source)
        if copy.is_dir():
            seen.append(copy)
    return tuple(root for root in dict.fromkeys(seen) if root != here)


def _in_its_checkout(root: Path) -> Path:
    managed = ManagedWorktree.at(root)
    record = None if managed is None else managed.claim.read()
    if managed is None or record is None:
        return root
    return Path(record.repo_root).resolve() / root.relative_to(managed.root)


def _checkout_signature(
    managed: ManagedWorktree,
) -> tuple[tuple[int, int, int] | None, ...]:
    def signature(path: Path) -> tuple[int, int, int] | None:
        try:
            stat = path.stat()
        except (OSError, RuntimeError, ValueError):
            return None
        return (stat.st_ino, stat.st_mtime_ns, stat.st_size)

    root = managed.root
    # The refusal of an untrusted repository's snapshot depends on its Git
    # config, not on the worktree's contents. Only the repository's own config
    # files are watched: a filter from global or included config stays until
    # the repository is trusted.
    admin = _linked_git_dir(root)
    admin_files = (
        ()
        if admin is None
        else (
            admin.parent.parent / "config",
            admin / "config.worktree",
            admin / "HEAD",
            admin / "commondir",
        )
    )
    return (
        signature(managed.claim.directory / RECORD_FILENAME),
        signature(root),
        signature(root / ".git"),
        *(signature(path) for path in admin_files),
    )


_MAX_GIT_METADATA_BYTES = 4096


def _read_git_metadata(path: Path) -> bytes | None:
    """A small regular file at ``path``, its parent already resolved, or None."""
    if _is_link_entry(path):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_GIT_METADATA_BYTES:
            return None
        raw_bytes = os.read(fd, _MAX_GIT_METADATA_BYTES + 1)
    finally:
        os.close(fd)
    return None if len(raw_bytes) > _MAX_GIT_METADATA_BYTES else raw_bytes


def parse_gitdir_pointer(dot_git: Path) -> Path | None:
    try:
        if (raw_bytes := _read_git_metadata(dot_git)) is None:
            return None
        first_line = raw_bytes.decode("utf-8", errors="replace").splitlines()[0]
        raw = (
            first_line.removeprefix("gitdir:").strip()
            if first_line.startswith("gitdir:")
            else ""
        )
        if not raw or "\x00" in raw:
            return None
        target = Path(raw)
        return (target if target.is_absolute() else dot_git.parent / target).resolve()
    except (OSError, RuntimeError, ValueError, IndexError):
        return None


def _linked_git_dir(root: Path) -> Path | None:
    return parse_gitdir_pointer(root / ".git")


def _a_session_can_restore(record: WorktreeRecord) -> bool:
    """Whether a session may still come back to the worktree and restore it
    from its recovery record. Not when every session the claim names was
    deleted: the record would then only reserve the name, and make the
    folder's leftover cleanup report it claimed; the snapshot ref alone keeps
    the work. A claim that names none (a session saved nowhere) may still
    have one.
    """
    return not record.session_dirs or any(
        folder.exists() for folder in record.session_dirs
    )


def _log_kept_by_prune(claim: WorktreeClaim, exc: Exception) -> None:
    logger.warning(
        "Keeping managed worktree %s/%s: retention cleanup failed",
        claim.bucket,
        claim.name,
        exc_info=exc,
    )


def _reap_candidate(
    claim: WorktreeClaim, record: WorktreeRecord, *, now_s: float | None = None
) -> bool:
    if record.session_dirs or record.reap_requested:
        return True
    return (
        not record.ever_held
        and record.base_commit is not None
        and not unattached_and_young(
            claim, record, time.time() if now_s is None else now_s
        )
    )


def _all_finished(
    claim: WorktreeClaim,
    record: WorktreeRecord,
    session_finished: Callable[[Path], bool],
    *,
    unattached_finished: Callable[[Path], bool] | None = None,
) -> bool:
    if record.reap_requested:
        return True
    if record.session_dirs:
        return all(session_finished(session_dir) for session_dir in record.session_dirs)
    if unattached_finished is None or record.ever_held or record.base_commit is None:
        return False
    if unattached_and_young(claim, record, time.time()):
        return False
    return unattached_finished(ManagedWorktree(claim=claim).root)


def _checkout_admin_dir(root: Path) -> Path:
    git = _git_python(root)
    try:
        with git.repo(root) as repo:
            admin = Path(repo.git.rev_parse("--absolute-git-dir").strip())
    except (git.invalid_git_repository_error, git.git_command_error) as e:
        raise WorktreeError(f"Failed to inspect worktree {root}: {e}") from e
    if admin.parent.name != "worktrees":
        raise WorktreeError(f"{root} is not a linked worktree.")
    return admin


def _move_to_trash(claim: WorktreeClaim, root: Path) -> Path:
    trash = WorktreeClaim.trash_root() / f"{claim.bucket}-{claim.name}-{uuid4().hex}"
    trash.parent.mkdir(parents=True, exist_ok=True)
    root.rename(trash)
    return trash


_DISALLOWED_MANAGED_PARTS = frozenset({
    ".",
    "..",
    CLAIMS_DIR_NAME,
    TEMPLATES_DIR_NAME,
    TRASH_DIR_NAME,
})
_FORBIDDEN_PART_CHARS = frozenset({"/", "\\", "\x00"})


def _is_link_entry(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or (is_junction is not None and is_junction())


def _is_safe_managed_dir(claim: WorktreeClaim, root: Path) -> bool:
    for part in (claim.bucket, claim.name):
        if (
            not part
            or part in _DISALLOWED_MANAGED_PARTS
            or not _FORBIDDEN_PART_CHARS.isdisjoint(part)
        ):
            return False
    managed_root = WORKTREES_DIR.path.resolve()
    bucket_path = managed_root / claim.bucket
    if root != bucket_path / claim.name:
        return False
    if _is_link_entry(bucket_path) or _is_link_entry(root):
        return False
    try:
        bucket_mode = os.lstat(bucket_path).st_mode
        root_mode = os.lstat(root).st_mode
    except OSError:
        return False
    if not stat.S_ISDIR(bucket_mode) or not stat.S_ISDIR(root_mode):
        return False
    return bucket_path.resolve() == bucket_path and root.resolve() == root


def _is_empty_or_git_file_only(root: Path) -> bool:
    try:
        if _is_link_entry(root) or not stat.S_ISDIR(os.lstat(root).st_mode):
            return False
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.name != ".git" or not entry.is_file(follow_symlinks=False):
                    return False
    except OSError:
        return False
    return True


def _resolve_commondir(git_dir: Path) -> Path:
    try:
        if (raw_bytes := _read_git_metadata(git_dir / "commondir")) is None:
            return git_dir
        lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        rel = lines[0].strip() if lines else ""
        if rel and "\x00" not in rel:
            rel_path = Path(rel)
            return (
                rel_path if rel_path.is_absolute() else git_dir / rel_path
            ).resolve()
    except (OSError, RuntimeError, ValueError):
        pass
    return git_dir


def _is_bare_repo_dir(repo_root: Path) -> bool:
    head = repo_root / "HEAD"
    worktrees = repo_root / "worktrees"
    return (
        not _is_link_entry(repo_root)
        and stat.S_ISDIR(os.lstat(repo_root).st_mode)
        and not _is_link_entry(head)
        and stat.S_ISREG(os.lstat(head).st_mode)
        and not _is_link_entry(worktrees)
        and stat.S_ISDIR(os.lstat(worktrees).st_mode)
    )


def _repo_common_git_dir(repo_root: Path) -> Path | None:
    dot_git = repo_root / ".git"
    try:
        if not os.path.lexists(dot_git):
            return repo_root.resolve() if _is_bare_repo_dir(repo_root) else None
        if _is_link_entry(dot_git):
            return None
        if stat.S_ISDIR(os.lstat(dot_git).st_mode):
            return dot_git.resolve()
        git_dir = parse_gitdir_pointer(dot_git)
        return None if git_dir is None else _resolve_commondir(git_dir)
    except (OSError, RuntimeError, ValueError):
        return None


def _admin_points_to_gitfile(
    entry_path: Path, worktrees_root: Path, expected_gitfile: Path
) -> bool:
    if _is_link_entry(entry_path):
        return False
    try:
        if entry_path.resolve().parent != worktrees_root:
            return False
        gitdir_file = entry_path / "gitdir"
        if _is_link_entry(gitdir_file) or not stat.S_ISREG(
            os.lstat(gitdir_file).st_mode
        ):
            return False
        lines = gitdir_file.read_text(encoding="utf-8", errors="replace").splitlines()
        raw = lines[0].strip() if lines else ""
        if not raw or "\x00" in raw:
            return False
        target = Path(raw)
        candidate = target if target.is_absolute() else entry_path / target
        resolved = candidate.parent.resolve() / candidate.name
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved == expected_gitfile


def _find_broken_admin_dirs(
    repo_root: Path, root: Path, *, trust_store: TrustedFoldersManager | None = None
) -> list[tuple[Path, Path, Path, tuple[int, int]]]:
    store = trust_store or trusted_folders_manager.for_session()
    if store.is_trusted(repo_root) is not True:
        return []
    common_dir = _repo_common_git_dir(repo_root)
    if common_dir is None:
        return []
    worktrees_dir = common_dir / "worktrees"
    try:
        if _is_link_entry(worktrees_dir) or not stat.S_ISDIR(
            os.lstat(worktrees_dir).st_mode
        ):
            return []
        worktrees_root = worktrees_dir.resolve()
        expected_gitfile = root.resolve() / ".git"
        matches: list[tuple[Path, Path, Path, tuple[int, int]]] = []
        with os.scandir(worktrees_root) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                try:
                    if _is_link_entry(entry_path):
                        continue
                    st = os.lstat(entry_path)
                    if not stat.S_ISDIR(st.st_mode):
                        continue
                except OSError:
                    continue
                if _admin_points_to_gitfile(
                    entry_path, worktrees_root, expected_gitfile
                ):
                    matches.append((
                        entry_path,
                        worktrees_root,
                        expected_gitfile,
                        (st.st_dev, st.st_ino),
                    ))
        return matches
    except (OSError, RuntimeError, ValueError):
        return []


def _remove_matched_admin_dirs(
    targets: Iterable[tuple[Path, Path, Path, tuple[int, int]]],
) -> None:
    for admin, worktrees_root, expected_gitfile, expected_identity in targets:
        try:
            if _is_link_entry(admin):
                continue
            st = os.lstat(admin)
            if not stat.S_ISDIR(st.st_mode):
                continue
            if st.st_ino != 0 and (st.st_dev, st.st_ino) != expected_identity:
                continue
            if not _admin_points_to_gitfile(admin, worktrees_root, expected_gitfile):
                continue
            shutil.rmtree(admin)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.debug(
                "Best-effort broken admin removal failed for %s: %s", admin, exc
            )


def _forget_checkout(
    admin: Path,
    repo_root: Path,
    branch: str | None,
    *,
    trust_store: TrustedFoldersManager | None = None,
) -> None:
    """What `git worktree remove` does once the checkout itself is gone."""
    # Moving the checkout stops its fsmonitor daemon, which deletes its socket
    # in this directory while the walk runs. Skip what vanished rather than
    # abort: a half-removed directory keeps the worktree registered, so the
    # branch cannot be deleted and every restore fails.
    shutil.rmtree(admin, onexc=_ignore_vanished)
    if branch is None:
        return
    git = _git_python(repo_root)
    try:
        with git.repo(repo_root) as repo:
            if GitRepo(repo).branch_exists(branch):
                _unhooked(repo, trust_store=trust_store, trust_root=repo_root).branch(
                    "-D", branch
                )
    except (git.invalid_git_repository_error, git.git_command_error, GitError) as e:
        raise WorktreeError(f"Failed to delete branch {branch!r}: {e}") from e


def _ignore_vanished(_func: object, _path: str, exc: BaseException) -> None:
    if not isinstance(exc, FileNotFoundError):
        raise exc


def _delete_trash_entry(entry: Path) -> None:
    try:
        remove_tree(entry)
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("Could not delete removed worktree %s yet: %s", entry, exc)


def _auto_worktree_name(prompt: str | None, suggested: str | None = None) -> str:
    # The model's answer and the raw prompt go through the same slugifier, so a
    # name that reaches git is portable however it was produced. Either can
    # reduce to "" or to a reserved device name such as "nul", neither of which
    # survives _validate_worktree_name, hence the walk down to a random slug.
    for text in (suggested, prompt):
        if text is None:
            continue
        name = worktree_name_from_text(text)
        if _is_portable_worktree_name(name):
            return name
    return create_slug()


def _auto_worktree_candidates(base_name: str) -> Iterator[str]:
    yield base_name
    for suffix in range(2, _MAX_AUTO_WORKTREE_ATTEMPTS + 1):
        yield worktree_name_with_suffix(base_name, suffix)


def _unhooked(
    repo: Any,
    *,
    cwd: Path | None = None,
    trust_store: TrustedFoldersManager | None = None,
    trust_root: Path | None = None,
) -> Any:
    """This repository's git, with the repository-configured commands and
    hooks disabled.

    `core.fsmonitor` is a command git runs to ask what changed, and a
    repository can name any command it likes. Every read of a working tree
    here is a read of somebody else's repository, so the hook is somebody
    else's command running with the user's privileges -- the same reason
    `vibe.core.system_prompt` passes `-c core.fsmonitor=` to every git it
    spawns.

    `core.hooksPath` is disabled on every call; it is the ref updates that
    make it load-bearing: snapshot(), remove(), and snapshot discard all
    run during cleanup or automatic retention, which no trust prompt gates.

    It matters more here than it did: automatic retention inspects worktrees
    without an explicit user action.

    Delegates to sanitized_git so the overridden keys have one
    definition.
    """
    return sanitized_git(repo, cwd=cwd, trust_store=trust_store, trust_root=trust_root)


def _report_checkout_progress(
    on_progress: WorktreeProgressCallback, completed: int, total: int
) -> None:
    on_progress(
        WorktreeCreationProgress(
            WorktreeCreationPhase.CHECKING_OUT,
            completed_files=completed,
            total_files=total,
        )
    )


def _log_create_timings(
    started: float,
    based: float,
    checked_out: float,
    *,
    name: str,
    copy_on_write: CopyOnWriteOutcome | None,
) -> None:
    logger.info(
        "Worktree created name=%s total_ms=%d base_ref_ms=%d checkout_ms=%d "
        "copy_on_write=%s",
        name,
        (time.monotonic() - started) * 1000,
        (based - started) * 1000,
        (checked_out - based) * 1000,
        copy_on_write,
    )


def _validate_worktree_name(name: str) -> None:
    if not _is_portable_worktree_name(name):
        raise WorktreeError(
            "--worktree NAME must be a single path segment with a portable filename."
        )


def _is_portable_worktree_name(name: str) -> bool:
    if not name or name in {".", ".."}:
        return False
    if name[-1] in {" ", "."} or not name.isprintable():
        return False
    if any(char in _INVALID_WORKTREE_NAME_CHARS for char in name):
        return False
    if name.split(".", 1)[0].upper() in _RESERVED_WORKTREE_NAMES:
        return False
    return Path(name).parts == (name,) and PureWindowsPath(name).parts == (name,)


def _delete_record_for(target: Path) -> None:
    if claim := WorktreeClaim.locate(target):
        claim.delete()


def own_worktrees_root(cwd: Path) -> Path | None:
    """Vibe's worktree folder for the repository holding ``cwd``, read without git."""
    try:
        return _own_worktrees_root(cwd)
    except (WorktreeError, OSError, RuntimeError, ValueError):
        return None


def _own_worktrees_root(cwd: Path) -> Path | None:
    for folder in (cwd, *cwd.parents):
        dot_git = folder / ".git"
        if not (dot_git.exists() or _is_link_entry(dot_git)):
            continue
        if dot_git.is_dir() and not _is_link_entry(dot_git):
            repo_root, common_git_dir = folder, dot_git.resolve()
        elif (common_git_dir := _linked_common_git_dir(dot_git)) is not None:
            repo_root = common_git_dir.parent
        else:
            return None
        return _worktree_root(repo_root, common_git_dir)
    return None


def _linked_common_git_dir(dot_git: Path) -> Path | None:
    # Git links back only to its own worktrees: a copied ``.git`` file has no link.
    if (git_dir := parse_gitdir_pointer(dot_git)) is None:
        return None
    try:
        if (raw_bytes := _read_git_metadata(git_dir / "gitdir")) is None:
            return None
        backlink = Path(raw_bytes.decode("utf-8").strip())
        if (git_dir / backlink).resolve() != dot_git.resolve():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    common_git_dir = _resolve_commondir(git_dir)
    if common_git_dir.name != ".git" or git_dir.parent != common_git_dir / "worktrees":
        return None
    return common_git_dir


def _worktree_root(repo_root: Path, common_git_dir: Path) -> Path:
    repo_dir = managed_bucket_name(repo_root, common_git_dir)
    managed_root = WORKTREES_DIR.path.resolve()
    target_root = (managed_root / repo_dir).resolve()
    if not target_root.is_relative_to(managed_root):
        raise WorktreeError(
            f"Managed worktree root {target_root} resolves outside {managed_root}."
        )
    return target_root


def _ensure_saved_directory(requested: Path) -> None:
    # Git does not store empty directories or ignored-only trees. Recreate a
    # missing saved cwd before consuming the recovery record.
    if requested.is_dir():
        return
    try:
        requested.mkdir(parents=True)
    except OSError as exc:
        raise WorktreeError(
            f"Restored worktree does not contain the saved directory {requested}."
        ) from exc


def _validate_existing_worktree(
    target: Path, expected_branch: str, expected_common_git_dir: Path
) -> None:
    git = _git_python(target)
    if _has_linked_path_component(target):
        raise WorktreeError(
            f"Path {target} contains a symbolic link or junction, "
            "not a stable git worktree path."
        )
    if not (target / ".git").is_file():
        raise WorktreeError(f"Path {target} already exists but is not a git worktree.")

    try:
        existing_repo = git.repo(target)
    except git.invalid_git_repository_error as e:
        raise WorktreeError(
            f"Path {target} already exists but is not a git worktree."
        ) from e

    try:
        rev_parse_parts = existing_repo.git.rev_parse(
            "--git-common-dir", "--abbrev-ref", "HEAD"
        ).splitlines()
    except git.git_command_error as e:
        raise WorktreeError(f"Failed to inspect worktree {target}: {e}") from e
    if len(rev_parse_parts) != _WORKTREE_REV_PARSE_PARTS:
        raise WorktreeError(
            f"Failed to inspect worktree {target}: expected git rev-parse to return "
            f"{_WORKTREE_REV_PARSE_PARTS} lines, got {len(rev_parse_parts)}."
        )
    common_dir_value, branch = rev_parse_parts

    existing_common_git_dir = GitRepo(existing_repo).resolve_git_dir(common_dir_value)
    if existing_common_git_dir != expected_common_git_dir:
        raise WorktreeError(f"Path {target} belongs to a different git repository.")

    if branch == "HEAD" or branch != expected_branch:
        actual = "detached HEAD" if branch == "HEAD" else branch
        raise WorktreeError(
            f"Path {target} is checked out on {actual!r}, expected {expected_branch!r}."
        )


def _validate_listed_worktree(target: Path) -> None:
    """The part of :func:`_validate_existing_worktree` a *listing* still needs.

    The callers that adopt a directory have to establish what it is: the path
    merely exists, and it has to be proven a worktree of this repository on the
    branch expected. A listing starts from the other end. Every record here came
    out of this repository's own ``git worktree list``, so the repository it
    belongs to and the branch it is on are things git has already answered.

    Re-asking costs a GitPython repository object plus a ``git rev-parse``
    subprocess *per worktree*, and that is the entire cost of listing: roughly
    29ms x 40 worktrees, ~1.15s, paid on every ``sessions.byId`` because
    resolving a session's project walks this listing.

    The filesystem checks stay. They cost a symlink check per path component
    and one ``.is_file()``, and they catch the one thing the record cannot: a
    path removed or swapped for a symlink since git wrote it.
    """
    if _has_linked_path_component(target):
        raise WorktreeError(
            f"Path {target} contains a symbolic link or junction, "
            "not a stable git worktree path."
        )
    if not (target / ".git").is_file():
        raise WorktreeError(f"Path {target} already exists but is not a git worktree.")


def _has_linked_path_component(path: Path) -> bool:
    current = Path(path.anchor) if path.anchor else Path()
    parts = path.parts[1:] if path.anchor else path.parts
    for index, part in enumerate(parts):
        current /= part
        # Root-level aliases such as macOS /tmp -> /private/tmp are controlled by
        # the operating system, not by the worktree directory hierarchy.
        if path.anchor and index == 0:
            continue
        is_junction = getattr(current, "is_junction", None)
        if current.is_symlink() or (is_junction is not None and is_junction()):
            return True
    return False


def _target_cwd(target: Path, relative_base: Path) -> Path:
    root = target.resolve()
    target_cwd = root / relative_base
    try:
        resolved_cwd = target_cwd.resolve(strict=True)
    except (OSError, RuntimeError) as e:
        raise WorktreeError(
            f"Worktree path {target_cwd} does not exist after checkout."
        ) from e
    if not resolved_cwd.is_dir():
        raise WorktreeError(f"Worktree path {target_cwd} is not a directory.")
    try:
        resolved_cwd.relative_to(root)
    except ValueError as e:
        raise WorktreeError(
            f"Worktree path {target_cwd} resolves outside worktree {root}."
        ) from e
    # Landing inside the worktree is not enough. `root` is already resolved, so
    # anything the join still moves is a link below it, and one pointing at a
    # sibling satisfies the check above while naming a directory nobody asked
    # for. That directory becomes the session's position, its write root and a
    # trust grant, so the redirect is refused rather than followed. Committing
    # the link would otherwise make this the branch's choice, not the user's.
    if resolved_cwd != target_cwd:
        raise WorktreeError(
            f"Worktree path {target_cwd} is reached through a symbolic link to "
            f"{resolved_cwd}."
        )
    current = resolved_cwd
    while current != root:
        git_marker = current / ".git"
        if git_marker.exists() or git_marker.is_symlink():
            raise WorktreeError(
                f"Worktree path {resolved_cwd} belongs to a different git repository."
            )
        current = current.parent
    return resolved_cwd
