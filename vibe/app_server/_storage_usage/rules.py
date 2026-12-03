"""Rules the storage estimates, the scan's offer and the removals share, so
a number or an offer never promises a removal that will not happen.

The estimates and the offer read the last scan; the removals apply the same
rule again to the disk at removal time.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat

from vibe.app_server._worktree_finished import (
    META_FILENAME,
    UNIFIED_DIR,
    meta_cwd,
    meta_worktree_paths,
    points_into,
    resolved,
)
from vibe.core.git.worktree.record import RESERVATION_GRACE_S, unattached_and_young
from vibe.core.trusted_folders import TrustedFoldersManager, TrustFileError

_MAX_GIT_POINTER_BYTES = 4096
_HEAD_REF_PREFIX = "ref: refs/heads/"

# A worktree bucket: ``<repo name>-<12 hex>``.
BUCKET_PATTERN = re.compile(r"^.+-[0-9a-f]{12}$")


@dataclass(frozen=True, slots=True)
class LinkedWorktreeInfo:
    admin_dir: Path
    repo_root: Path
    branch: str | None


def _read_small_regular_file(path: Path) -> str | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_GIT_POINTER_BYTES:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def parse_gitdir_target(git_file: Path) -> Path | None:
    text = _read_small_regular_file(git_file)
    if text is None:
        return None
    for line in text.splitlines():
        if line.startswith("gitdir:"):
            target_str = line.removeprefix("gitdir:").strip()
            if not target_str or "\x00" in target_str:
                return None
            raw_target = Path(target_str)
            return (
                raw_target
                if raw_target.is_absolute()
                else (git_file.parent / raw_target)
            )
    return None


def _backlink_matches(admin: Path, expected_git_file: Path) -> bool:
    backlink_text = _read_small_regular_file(admin / "gitdir")
    if backlink_text is None:
        return False
    backlink_str = backlink_text.strip()
    if not backlink_str or "\x00" in backlink_str:
        return False
    raw_backlink = Path(backlink_str)
    backlink = raw_backlink if raw_backlink.is_absolute() else (admin / raw_backlink)
    try:
        return backlink.resolve() == expected_git_file
    except (OSError, ValueError):
        return False


def _commondir_matches(admin: Path) -> bool:
    common_text = _read_small_regular_file(admin / "commondir")
    if common_text is None:
        return False
    common_str = common_text.strip()
    if not common_str or "\x00" in common_str:
        return False
    raw_common = Path(common_str)
    common = raw_common if raw_common.is_absolute() else (admin / raw_common)
    try:
        return common.resolve() == admin.parent.parent
    except (OSError, ValueError):
        return False


def _read_head_branch(admin: Path) -> str | None:
    head_text = _read_small_regular_file(admin / "HEAD")
    if head_text is None:
        return None
    first_line = head_text.strip()
    if not first_line.startswith(_HEAD_REF_PREFIX):
        return None
    return first_line.removeprefix(_HEAD_REF_PREFIX).strip() or None


def _resolve_linked_admin(raw_admin: Path) -> tuple[Path, Path] | None:
    try:
        if (
            not stat.S_ISDIR(os.lstat(raw_admin).st_mode)
            or not stat.S_ISDIR(os.lstat(raw_admin.parent).st_mode)
            or not stat.S_ISDIR(os.lstat(raw_admin.parent.parent).st_mode)
        ):
            return None
        admin = raw_admin.resolve()
        if admin.parent.name != "worktrees" or admin.parent.parent.name != ".git":
            return None
        repo_root = admin.parent.parent.parent
        if repo_root == admin.parent.parent or not repo_root.is_dir():
            return None
        return admin, repo_root
    except (OSError, ValueError):
        return None


def inspect_linked_worktree(path: Path) -> LinkedWorktreeInfo | None:
    """Resolve a linked git worktree from its ``.git`` file without running git.

    Requires ``.git`` to be a regular file pointing to ``<repo>/.git/worktrees/<name>``
    whose own ``gitdir`` file points back to ``path / ".git"``.
    """
    git_file = path / ".git"
    raw_admin = parse_gitdir_target(git_file)
    if raw_admin is None:
        return None
    resolved_admin = _resolve_linked_admin(raw_admin)
    if resolved_admin is None:
        return None
    admin, repo_root = resolved_admin
    try:
        expected_git_file = git_file.resolve()
    except (OSError, ValueError):
        return None
    if not _backlink_matches(admin, expected_git_file) or not _commondir_matches(admin):
        return None
    return LinkedWorktreeInfo(
        admin_dir=admin, repo_root=repo_root, branch=_read_head_branch(admin)
    )


def worktree_locked(admin_dir: Path) -> bool:
    return os.path.lexists(admin_dir / "locked")


def persisted_trust() -> TrustedFoldersManager:
    try:
        return TrustedFoldersManager.read_file()
    except (OSError, TrustFileError):
        return TrustedFoldersManager.from_decisions({"trusted": [], "untrusted": []})


__all__ = [
    "BUCKET_PATTERN",
    "META_FILENAME",
    "RESERVATION_GRACE_S",
    "UNIFIED_DIR",
    "LinkedWorktreeInfo",
    "inspect_linked_worktree",
    "meta_cwd",
    "meta_worktree_paths",
    "parse_gitdir_target",
    "persisted_trust",
    "points_into",
    "resolved",
    "unattached_and_young",
    "worktree_locked",
]
