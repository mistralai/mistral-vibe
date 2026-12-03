from __future__ import annotations

import os
from pathlib import Path
import shutil

from git import Repo
import pytest

from vibe.core.git.worktree import (
    BrokenCheckoutError,
    ManagedWorktree,
    WorktreeReleaseOutcome,
    WorktreeRepository,
    repository as worktree_repository,
)
from vibe.core.trusted_folders import TrustedFoldersManager


def _init_repo(root: Path) -> Repo:
    root.mkdir(parents=True, exist_ok=True)
    repo = Repo.init(root, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (root / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    return repo


def _managed_worktree(
    repo_root: Path, name: str, session_dir: Path | None = None
) -> ManagedWorktree:
    with WorktreeRepository.open(repo_root) as repository:
        prepared = repository.prepare_auto(suggested_name=name)
    managed = ManagedWorktree.at(prepared.root)
    assert managed is not None
    managed.hold(name, session_dir=session_dir or repo_root / "sessions" / name)
    managed.release_holder(name)
    return managed


def _break(root: Path, mode: str) -> None:
    git_file = root / ".git"
    if mode == "missing_git":
        git_file.unlink()
    elif mode == "dangling_gitdir":
        text = git_file.read_text(encoding="utf-8").strip()
        admin = Path(text.removeprefix("gitdir:").strip())
        shutil.rmtree(admin)
    elif mode == "corrupt_git_file":
        git_file.write_text("not a gitdir pointer\n", encoding="utf-8")
    elif mode == "missing_head":
        text = git_file.read_text(encoding="utf-8").strip()
        admin = Path(text.removeprefix("gitdir:").strip())
        (admin / "HEAD").unlink()
    elif mode == "missing_commondir":
        text = git_file.read_text(encoding="utf-8").strip()
        admin = Path(text.removeprefix("gitdir:").strip())
        (admin / "commondir").unlink()
    elif mode == "empty_git_dir":
        git_file.unlink()
        git_file.mkdir()
    else:
        raise ValueError(f"Unknown mode: {mode}")


def test_reap_auto_removes_empty_broken_checkout(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "empty-broken")
    for entry in managed.root.iterdir():
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()

    release = managed.reap_if_finished(lambda _: True)

    assert release is not None
    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed.root.exists()
    assert managed.claim.read() is None
    assert not managed.claim.directory.exists()


@pytest.mark.parametrize("mode", ["dangling_gitdir", "corrupt_git_file"])
def test_reap_auto_removes_dangling_git_pointer_only_checkout(
    tmp_path: Path, mode: str
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, f"pointer-{mode}")
    for entry in managed.root.iterdir():
        if entry.name == ".git":
            continue
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    _break(managed.root, mode)

    release = managed.reap_if_finished(lambda _: True)

    assert release is not None
    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed.root.exists()
    assert managed.claim.read() is None


@pytest.mark.parametrize("mode", ["missing_git", "dangling_gitdir", "corrupt_git_file"])
def test_reap_keeps_non_empty_broken_checkout(tmp_path: Path, mode: str) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, f"non-empty-{mode}")
    (managed.root / "uncommitted.txt").write_text("keep me\n")
    _break(managed.root, mode)

    with pytest.raises(BrokenCheckoutError):
        managed.reap_if_finished(lambda _: True)

    assert managed.root.is_dir()
    assert (managed.root / "uncommitted.txt").read_text() == "keep me\n"
    assert managed.claim.read() is not None


@pytest.mark.parametrize(
    "mode",
    [
        "missing_git",
        "dangling_gitdir",
        "corrupt_git_file",
        "missing_head",
        "missing_commondir",
        "empty_git_dir",
    ],
)
def test_remove_broken_cleans_non_empty_checkout_and_prunes_trusted_repo(
    tmp_path: Path, mode: str
) -> None:
    repo_root = tmp_path / "repo"
    repo = _init_repo(repo_root)
    managed = _managed_worktree(repo_root, f"broken-{mode}")
    branch = managed.claim.read()
    assert branch is not None
    admin_dir = repo_root / ".git" / "worktrees" / managed.claim.name
    assert admin_dir.is_dir()
    _break(managed.root, mode)
    managed.mark_broken(BrokenCheckoutError("broken"))
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert release.branch_deleted is False
    assert not managed.root.exists()
    assert managed.claim.read() is None
    assert managed.claim.read_unremovable() is None
    assert not managed.claim.directory.exists()
    assert not admin_dir.exists()
    assert branch.branch in [head.name for head in repo.heads]


def test_remove_broken_skips_git_prune_for_untrusted_repo(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "untrusted-broken")
    admin_dir = repo_root / ".git" / "worktrees" / managed.claim.name
    assert admin_dir.is_dir()
    _break(managed.root, "missing_git")
    trust_store = TrustedFoldersManager.from_decisions({"trusted": [], "untrusted": []})

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed.root.exists()
    assert managed.claim.read() is None
    assert admin_dir.is_dir()


def test_remove_broken_succeeds_when_repo_root_was_deleted(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "gone-repo")
    shutil.rmtree(repo_root)
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed.root.exists()
    assert managed.claim.read() is None


def test_remove_broken_refuses_healthy_checkout(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "healthy")

    release = managed.remove_broken()

    assert release.outcome is WorktreeReleaseOutcome.KEPT_CANCELLED
    assert managed.root.is_dir()
    assert managed.claim.read() is not None


def test_remove_broken_refuses_held_checkout(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "held-broken")
    _break(managed.root, "missing_git")
    managed.hold("live-session")
    try:
        release = managed.remove_broken()
    finally:
        managed.release_holder("live-session")

    assert release.outcome is WorktreeReleaseOutcome.KEPT_IN_USE
    assert managed.root.is_dir()
    assert managed.claim.read() is not None


def test_remove_broken_refuses_symlink_directory(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "symlinked")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("do not delete\n")
    shutil.rmtree(managed.root)
    managed.root.symlink_to(outside, target_is_directory=True)

    release = managed.remove_broken()

    assert release.outcome is WorktreeReleaseOutcome.KEPT_UNMANAGED
    assert (outside / "precious.txt").read_text() == "do not delete\n"
    assert managed.root.is_symlink()


def test_remove_broken_refuses_when_session_is_not_finished(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "active-broken")
    _break(managed.root, "missing_git")

    release = managed.remove_broken(session_finished=lambda _: False)

    assert release.outcome is WorktreeReleaseOutcome.KEPT_CANCELLED
    assert managed.root.is_dir()
    assert managed.claim.read() is not None


def test_prune_keeps_active_empty_broken_checkout(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "active-empty")
    for entry in managed.root.iterdir():
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()

    with caplog.at_level("WARNING", logger="vibe"):
        first = ManagedWorktree.prune(0, session_finished=lambda _: False)
        second = ManagedWorktree.prune(0, session_finished=lambda _: False)

    assert first == 0
    assert second == 0
    assert managed.root.is_dir()
    assert managed.claim.read() is not None
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "checkout is broken" in warnings[0]


def test_remove_broken_refuses_junction_and_sibling_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    sibling = _managed_worktree(repo_root, "sibling")
    (sibling.root / "precious.txt").write_text("keep\n")
    managed = _managed_worktree(repo_root, "redirected")
    shutil.rmtree(managed.root)
    managed.root.symlink_to(sibling.root, target_is_directory=True)

    assert managed.remove_broken().outcome is WorktreeReleaseOutcome.KEPT_UNMANAGED
    assert (sibling.root / "precious.txt").read_text() == "keep\n"

    managed.root.unlink()
    managed.root.mkdir()
    monkeypatch.setattr(Path, "is_junction", lambda self: self == managed.root)

    assert managed.remove_broken().outcome is WorktreeReleaseOutcome.KEPT_UNMANAGED
    assert managed.root.is_dir()


@pytest.mark.parametrize("mode", ["empty", "dangling_git_file"])
def test_probe_release_reports_removed_for_empty_broken_checkout(
    tmp_path: Path, mode: str
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, f"probe-{mode}")
    for entry in managed.root.iterdir():
        if mode == "dangling_git_file" and entry.name == ".git":
            continue
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    if mode == "dangling_git_file":
        _break(managed.root, "dangling_gitdir")

    release = managed.probe_release()

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert managed.root.is_dir()
    assert managed.claim.read() is not None


def test_probe_release_raises_for_non_empty_broken_checkout(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "probe-non-empty")
    _break(managed.root, "missing_git")

    with pytest.raises(BrokenCheckoutError):
        managed.probe_release()


def test_remove_broken_preserves_unrelated_missing_user_worktree_admin(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo = _init_repo(repo_root)
    user_wt = tmp_path / "external-drive-wt"
    repo.git.worktree("add", "-b", "user-branch", str(user_wt))
    user_admin = repo_root / ".git" / "worktrees" / user_wt.name
    assert user_admin.is_dir()
    shutil.rmtree(user_wt)

    managed = _managed_worktree(repo_root, "managed-broken")
    managed_admin = repo_root / ".git" / "worktrees" / managed.claim.name
    assert managed_admin.is_dir()
    _break(managed.root, "missing_git")
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed.root.exists()
    assert not managed_admin.exists()
    assert user_admin.is_dir()


def test_remove_broken_never_follows_symlink_admin_entry(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "symlink-admin")
    managed_admin = repo_root / ".git" / "worktrees" / managed.claim.name
    outside = tmp_path / "outside-admin"
    outside.mkdir()
    (outside / "gitdir").write_text(f"{managed.root / '.git'}\n", encoding="utf-8")
    (outside / "precious.txt").write_text("keep\n", encoding="utf-8")
    shutil.rmtree(managed_admin)
    managed_admin.symlink_to(outside, target_is_directory=True)
    _break(managed.root, "missing_git")
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed.root.exists()
    assert managed_admin.is_symlink()
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep\n"


def test_remove_broken_does_not_delete_admin_created_after_vacating_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "raced-name")
    old_admin = repo_root / ".git" / "worktrees" / managed.claim.name
    shutil.rmtree(old_admin)
    _break(managed.root, "missing_git")
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    fresh_admin = repo_root / ".git" / "worktrees" / f"{managed.claim.name}-fresh"
    real_move = worktree_repository._move_to_trash

    def _move_and_recreate(claim, root: Path) -> Path:
        trash = real_move(claim, root)
        fresh_admin.mkdir(parents=True)
        (fresh_admin / "gitdir").write_text(f"{root / '.git'}\n", encoding="utf-8")
        return trash

    monkeypatch.setattr(worktree_repository, "_move_to_trash", _move_and_recreate)

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert fresh_admin.is_dir()


def test_remove_broken_cleans_admin_entry_in_bare_repo(tmp_path: Path) -> None:
    seed_root = tmp_path / "seed"
    _init_repo(seed_root)
    bare_root = tmp_path / "repo.git"
    Repo.clone_from(str(seed_root), str(bare_root), bare=True)
    managed = _managed_worktree(bare_root, "bare-broken")
    managed_admin = bare_root / "worktrees" / managed.claim.name
    assert managed_admin.is_dir()
    _break(managed.root, "missing_git")
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(bare_root)],
        "untrusted": [],
    })

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed.root.exists()
    assert not managed_admin.exists()


def test_mark_broken_and_marked_broken_survive_nul_byte_git_file(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "nul-gitdir")
    (managed.root / ".git").write_bytes(b"gitdir: foo\x00bar\n")

    managed.mark_broken(BrokenCheckoutError("corrupt gitdir"))

    assert managed.marked_broken() is True


def test_remove_broken_admin_survives_vanishing_sibling_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "vanishing-sibling")
    managed_admin = repo_root / ".git" / "worktrees" / managed.claim.name
    assert managed_admin.is_dir()
    _break(managed.root, "missing_git")
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    worktrees_dir = (repo_root / ".git" / "worktrees").resolve()

    class _VanishingEntry:
        name = "gone-sibling"
        path = str(worktrees_dir / "gone-sibling")

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            raise FileNotFoundError(self.path)

    real_scandir = os.scandir

    class _WrappedScandir:
        def __init__(self, path: object) -> None:
            self._inner = real_scandir(path)  # type: ignore[arg-type]

        def __enter__(self):
            entries = list(self._inner.__enter__())
            return iter([_VanishingEntry(), *entries])

        def __exit__(self, *args: object) -> None:
            self._inner.__exit__(*args)

    def _scandir(path: object = "."):
        if isinstance(path, (str, os.PathLike)) and Path(path) == worktrees_dir:
            return _WrappedScandir(path)
        return real_scandir(path)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "scandir", _scandir)

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed_admin.exists()


def test_remove_broken_does_not_delete_sibling_admin_when_dot_git_is_symlink(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo = _init_repo(repo_root)
    sibling = tmp_path / "sibling-wt"
    repo.git.worktree("add", "-b", "sibling-branch", str(sibling))
    sibling_admin = repo_root / ".git" / "worktrees" / sibling.name
    assert sibling_admin.is_dir()

    managed = _managed_worktree(repo_root, "symlink-dot-git")
    managed_admin = repo_root / ".git" / "worktrees" / managed.claim.name
    shutil.rmtree(sibling)
    (managed.root / ".git").unlink()
    (managed.root / ".git").symlink_to(sibling / ".git")
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed_admin.exists()
    assert sibling_admin.is_dir()


def test_remove_broken_cleans_own_admin_when_dot_git_is_symlink_loop(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "loop-dot-git")
    managed_admin = repo_root / ".git" / "worktrees" / managed.claim.name
    assert managed_admin.is_dir()
    (managed.root / ".git").unlink()
    (managed.root / ".git").symlink_to(managed.root / ".git")
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert not managed_admin.exists()


def test_marked_broken_clears_when_admin_head_or_commondir_is_repaired(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "repaired-admin")
    admin = repo_root / ".git" / "worktrees" / managed.claim.name
    head_bytes = (admin / "HEAD").read_bytes()
    (admin / "HEAD").unlink()
    managed.mark_broken(BrokenCheckoutError("missing HEAD"))
    assert managed.marked_broken() is True

    (admin / "HEAD").write_bytes(head_bytes)

    assert managed.marked_broken() is False


def test_remove_broken_cleans_admin_entry_when_checkout_dir_is_missing(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "already-gone")
    managed_admin = repo_root / ".git" / "worktrees" / managed.claim.name
    assert managed_admin.is_dir()
    shutil.rmtree(managed.root)
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.NOT_FOUND
    assert managed.claim.read() is None
    assert not managed_admin.exists()


def test_remove_broken_cleans_admin_entry_when_checkout_vanishes_before_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    managed = _managed_worktree(repo_root, "vanished-before-move")
    managed_admin = repo_root / ".git" / "worktrees" / managed.claim.name
    assert managed_admin.is_dir()
    _break(managed.root, "missing_git")
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    def _vanish(_claim: object, root: Path) -> Path:
        shutil.rmtree(root)
        raise FileNotFoundError(root)

    monkeypatch.setattr(worktree_repository, "_move_to_trash", _vanish)

    release = managed.remove_broken(trust_store=trust_store)

    assert release.outcome is WorktreeReleaseOutcome.NOT_FOUND
    assert managed.claim.read() is None
    assert not managed_admin.exists()


def test_parse_gitdir_pointer_rejects_oversized_file(tmp_path: Path) -> None:
    target = tmp_path / "admin"
    target.mkdir()
    dot_git = tmp_path / ".git"
    dot_git.write_text(f"gitdir: {target}\n" + ("x" * 5000), encoding="utf-8")

    assert worktree_repository.parse_gitdir_pointer(dot_git) is None
