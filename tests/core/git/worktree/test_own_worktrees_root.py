from __future__ import annotations

import os
from pathlib import Path
import sys
import threading

from git import Repo
import pytest

from vibe.core.git.worktree import WorktreeRepository, own_worktrees_root


def _init_repo(root: Path, *, separate_git_dir: Path | None = None) -> Path:
    root.mkdir(parents=True)
    repo = Repo.init(
        root,
        initial_branch="main",
        separate_git_dir=separate_git_dir,
        allow_unsafe_options=True,
    )
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (root / "sub").mkdir()
    (root / "sub" / "file.txt").write_text("hello\n")
    repo.index.add(["sub/file.txt"])
    repo.index.commit("initial")
    repo.close()
    return root


def _managed_worktree(root: Path) -> Path:
    with WorktreeRepository.open(root) as repository:
        return repository.prepare_auto(suggested_name="feature").root


def _expected(root: Path) -> Path:
    with WorktreeRepository.open(root) as repository:
        return repository.worktree_root


def test_finds_the_folder_git_names_from_every_checkout(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "proj")
    worktree = _managed_worktree(repo)
    link = tmp_path / "link"
    link.symlink_to(repo)

    roots = {
        own_worktrees_root(place.resolve())
        for place in (repo, repo / "sub", worktree, worktree / "sub", link / "sub")
    }

    assert roots == {_expected(repo)}


def test_a_folder_outside_any_repository_has_none(tmp_path: Path) -> None:
    assert own_worktrees_root(tmp_path.resolve()) is None


@pytest.mark.parametrize("target", ["main", "worktree"])
def test_a_copied_git_file_does_not_borrow_worktrees_of_another_repository(
    tmp_path: Path, target: str
) -> None:
    repo = _init_repo(tmp_path / "proj")
    worktree = _managed_worktree(repo)
    git_dir = (
        repo / ".git"
        if target == "main"
        else Path((worktree / ".git").read_text().removeprefix("gitdir:").strip())
    )
    spoof = tmp_path / "download" / "proj"
    spoof.mkdir(parents=True)
    (spoof / ".git").write_text(f"gitdir: {git_dir}\n")

    assert own_worktrees_root(spoof.resolve()) is None


def test_a_linked_git_folder_does_not_borrow_worktrees_of_another_repository(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "proj")
    spoof = tmp_path / "download" / "proj"
    spoof.mkdir(parents=True)
    (spoof / ".git").symlink_to(repo / ".git")

    assert own_worktrees_root(spoof.resolve()) is None


def test_a_separate_git_dir_repository_has_none(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "proj", separate_git_dir=tmp_path / "proj.git")
    linked = tmp_path / "linked"
    git = Repo(repo)
    git.git.worktree("add", str(linked), "-b", "linked")
    git.close()

    assert own_worktrees_root(repo.resolve()) is None
    assert own_worktrees_root(linked.resolve()) is None


def test_a_forged_worktree_admin_folder_does_not_borrow_another_repository(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "code" / "proj")
    _managed_worktree(repo)
    spoof = tmp_path / "download" / "proj"
    (spoof / ".fake").mkdir(parents=True)
    (spoof / ".git").write_text("gitdir: .fake\n")
    (spoof / ".fake" / "gitdir").write_text("../.git\n")
    (spoof / ".fake" / "commondir").write_text(f"{repo / '.git'}\n")

    assert own_worktrees_root(spoof.resolve()) is None


def _forged_admin_folder(tmp_path: Path) -> Path:
    spoof = tmp_path / "download" / "proj"
    (spoof / ".x").mkdir(parents=True)
    (spoof / ".git").write_text("gitdir: .x\n")
    return spoof


def _backlink(worktree: Path) -> Path:
    git_dir = Path((worktree / ".git").read_text().removeprefix("gitdir:").strip())
    return git_dir / "gitdir"


def test_a_linked_backlink_is_refused(tmp_path: Path) -> None:
    worktree = _managed_worktree(_init_repo(tmp_path / "proj"))
    backlink = _backlink(worktree)
    moved = tmp_path / "backlink"
    backlink.rename(moved)
    backlink.symlink_to(moved)

    assert own_worktrees_root(worktree.resolve()) is None


def test_an_oversized_backlink_is_refused(tmp_path: Path) -> None:
    worktree = _managed_worktree(_init_repo(tmp_path / "proj"))
    backlink = _backlink(worktree)
    backlink.write_text(backlink.read_text() + "\n" * 8192)

    assert own_worktrees_root(worktree.resolve()) is None


@pytest.mark.skipif(sys.platform == "win32", reason="FIFOs are POSIX only")
def test_a_fifo_backlink_does_not_block(tmp_path: Path) -> None:
    spoof = _forged_admin_folder(tmp_path)
    fifo = spoof / ".x" / "gitdir"
    os.mkfifo(fifo)
    result: list[Path | None] = []
    lookup = threading.Thread(
        target=lambda: result.append(own_worktrees_root(spoof.resolve())), daemon=True
    )

    lookup.start()
    lookup.join(timeout=5)
    blocked = lookup.is_alive()
    if blocked:
        with fifo.open("w"):
            pass
        lookup.join()

    assert not blocked
    assert result == [None]


def test_a_commondir_in_a_symlink_loop_has_none(tmp_path: Path) -> None:
    spoof = _forged_admin_folder(tmp_path)
    admin = spoof / ".x"
    (admin / "gitdir").write_text("../.git\n")
    (admin / "commondir").write_text("l1/y\n")
    (admin / "l1").symlink_to(admin / "l2")
    (admin / "l2").symlink_to(admin / "l1")

    assert own_worktrees_root(spoof.resolve()) is None
