from __future__ import annotations

from pathlib import Path
import subprocess

from git import Git, Repo
from git.exc import GitCommandError
import pytest

from vibe.core.git.worktree import (
    ManagedWorktree,
    PreparedWorktree,
    WorktreeReleaseOutcome,
    WorktreeRepository,
)
from vibe.core.trusted_folders import TrustedFoldersManager


def _init_repo(root: Path) -> Repo:
    root.mkdir(parents=True, exist_ok=True)
    repo = Repo.init(root, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    for message in ("initial", "second"):
        (root / f"{message}.txt").write_text(f"{message}\n")
        repo.index.add([f"{message}.txt"])
        repo.index.commit(message)
    return repo


def _shallow_clone_worktree(
    tmp_path: Path, name: str
) -> tuple[Repo, Repo, ManagedWorktree]:
    origin = _init_repo(tmp_path / "origin")
    clone_root = tmp_path / "clone"
    clone = Repo.clone_from(f"file://{origin.working_tree_dir}", clone_root, depth=1)
    clone.config_writer().set_value("user", "name", "Tester").release()
    clone.config_writer().set_value("user", "email", "t@example.com").release()
    with WorktreeRepository.open(clone_root) as repository:
        prepared = repository.prepare_auto(suggested_name=name)
    managed = ManagedWorktree.at(prepared.root)
    assert managed is not None
    managed.hold(name, session_dir=tmp_path / "sessions" / name)
    managed.release_holder(name)
    return origin, clone, managed


def _trusted(repo_root: Path) -> TrustedFoldersManager:
    return TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })


def _prepared(
    managed: ManagedWorktree, trust_store: TrustedFoldersManager | None = None
) -> PreparedWorktree:
    record = managed.claim.read()
    assert record is not None and record.base_commit is not None
    return PreparedWorktree(
        name=managed.claim.name,
        branch=record.branch,
        root=managed.root,
        path=managed.root,
        repo_root=record.repo_root,
        base_commit=record.base_commit,
        created=True,
        branch_created=record.branch_created,
        trust_store=trust_store,
    )


def _detach_at_commit_without_its_parent(
    managed: ManagedWorktree, missing_parent: str
) -> str:
    repo = Repo(managed.root)
    tree = repo.git.rev_parse("HEAD^{tree}").strip()
    commit = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
        cwd=managed.root,
        input=(
            f"tree {tree}\n"
            f"parent {missing_parent}\n"
            "author Tester <t@example.com> 1700000000 +0000\n"
            "committer Tester <t@example.com> 1700000000 +0000\n"
            "\n"
            "fetched alone, without its parent\n"
        ),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    repo.git.checkout("--detach")
    repo.git.update_ref("--no-deref", "HEAD", commit)
    return commit


def test_a_commit_on_the_shallow_boundary_is_counted(tmp_path: Path) -> None:
    _, _, managed = _shallow_clone_worktree(tmp_path, "shallow-counted")
    assert (tmp_path / "clone" / ".git" / "shallow").exists()
    repo = Repo(managed.root)
    repo.git.checkout("--detach")
    repo.index.commit("on the shallow boundary")

    cleanup = _prepared(managed).inspect_for_cleanup()

    assert cleanup.new_commit_count == 1
    assert cleanup.reasons == ("1 commit added during this session",)


def test_commit_whose_parent_is_missing_is_counted(tmp_path: Path) -> None:
    origin, _, managed = _shallow_clone_worktree(tmp_path, "shallow-inspect")
    _detach_at_commit_without_its_parent(managed, origin.commit("HEAD~1").hexsha)

    cleanup = _prepared(managed).inspect_for_cleanup()

    assert cleanup.new_commit_count == 1
    assert cleanup.is_clean is False


def test_reap_saves_and_removes_a_worktree_whose_head_parent_is_missing(
    tmp_path: Path,
) -> None:
    origin, clone, managed = _shallow_clone_worktree(tmp_path, "shallow-reap")
    head = _detach_at_commit_without_its_parent(managed, origin.commit("HEAD~1").hexsha)
    (managed.root / "untracked.txt").write_text("keep me\n")

    release = managed.reap_if_finished(lambda _: True)

    assert release is not None
    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert release.snapshot_ref is not None
    assert clone.git.rev_parse(f"{release.snapshot_ref}^").strip() == head
    assert clone.git.show(f"{release.snapshot_ref}:untracked.txt").strip() == "keep me"
    assert not managed.root.exists()
    assert managed.claim.read() is None


def _forget_start_commit(managed: ManagedWorktree, absent: str) -> None:
    record = managed.claim.read()
    assert record is not None
    managed.claim.write(record.model_copy(update={"base_commit": absent}))


def test_inspection_says_so_when_the_start_commit_is_missing(tmp_path: Path) -> None:
    origin, _, managed = _shallow_clone_worktree(tmp_path, "shallow-start-inspect")
    _forget_start_commit(managed, origin.commit("HEAD~1").hexsha)

    cleanup = _prepared(managed, _trusted(tmp_path / "clone")).inspect_for_cleanup()

    assert cleanup.new_commit_count is None
    assert cleanup.is_clean is False
    assert cleanup.reasons == (
        "its whole checkout (the commit it started from is missing locally)",
    )


def test_reap_saves_the_whole_checkout_when_the_start_commit_is_missing(
    tmp_path: Path,
) -> None:
    origin, clone, managed = _shallow_clone_worktree(tmp_path, "shallow-start-reap")
    head = clone.git.rev_parse("HEAD").strip()
    _forget_start_commit(managed, origin.commit("HEAD~1").hexsha)
    (managed.root / "initial.txt").write_text("changed\n")
    (managed.root / "untracked.txt").write_text("keep me\n")
    trust_store = _trusted(tmp_path / "clone")

    release = managed.reap_if_finished(lambda _: True, trust_store=trust_store)

    assert release is not None
    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert release.snapshot_ref is not None
    snapshot = release.snapshot_ref
    assert clone.git.rev_parse(f"{snapshot}^").strip() == head
    assert clone.git.show(f"{snapshot}:initial.txt").strip() == "changed"
    assert clone.git.show(f"{snapshot}:untracked.txt").strip() == "keep me"
    assert not managed.root.exists()
    assert managed.claim.read() is None


def test_an_untrusted_worktree_is_kept_when_its_start_commit_is_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    origin, _, managed = _shallow_clone_worktree(tmp_path, "shallow-start-untrusted")
    _forget_start_commit(managed, origin.commit("HEAD~1").hexsha)
    trust_store = TrustedFoldersManager.from_decisions({"trusted": [], "untrusted": []})

    release = managed.reap_if_finished(lambda _: True, trust_store=trust_store)

    assert release is not None
    assert release.outcome is WorktreeReleaseOutcome.KEPT_DIRTY
    assert "without the commit the worktree started from" in caplog.text
    assert release.untrusted_repo_root == tmp_path / "clone"
    assert release.reasons == (
        "its whole checkout (the commit it started from is missing locally)",
    )
    assert managed.root.is_dir()


def test_an_untouched_worktree_on_a_shallow_clone_is_clean(tmp_path: Path) -> None:
    _, _, managed = _shallow_clone_worktree(tmp_path, "shallow-untouched")

    cleanup = _prepared(managed).inspect_for_cleanup()
    release = managed.reap_if_finished(lambda _: True)

    assert cleanup.new_commit_count == 0
    assert cleanup.is_clean is True
    assert release is not None
    assert release.outcome is WorktreeReleaseOutcome.REMOVED


def _git_that_cannot_walk_past_a_missing_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, ...]]:
    walks: list[tuple[str, ...]] = []

    def rev_list(self: Git, *args: str, **kwargs: object) -> str:
        walks.append(args)
        raise GitCommandError("rev-list", 128, stderr="Could not read a commit")

    monkeypatch.setattr(Git, "rev_list", rev_list, raising=False)
    return walks


def test_commits_are_not_counted_when_git_cannot_walk_past_a_missing_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, clone, managed = _shallow_clone_worktree(tmp_path, "shallow-old-git")
    head = _detach_at_commit_without_its_parent(managed, origin.commit("HEAD~1").hexsha)
    record = managed.claim.read()
    assert record is not None
    walks = _git_that_cannot_walk_past_a_missing_commit(monkeypatch)

    cleanup = _prepared(managed).inspect_for_cleanup()
    release = managed.reap_if_finished(lambda _: True)

    assert walks[-2:] == [
        ("--missing=allow-any", "--count", f"{record.base_commit}..HEAD"),
        ("--count", f"{record.base_commit}..HEAD"),
    ]
    assert cleanup.new_commit_count is None
    assert cleanup.reasons == ("its whole checkout (its commits could not be counted)",)
    assert release is not None
    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    assert clone.git.rev_parse(f"{release.snapshot_ref}^").strip() == head


def test_a_missing_start_commit_is_noticed_even_when_git_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, _, managed = _shallow_clone_worktree(tmp_path, "shallow-counting-git")
    _forget_start_commit(managed, origin.commit("HEAD~1").hexsha)
    monkeypatch.setattr(
        Git, "rev_list", lambda self, *args, **kwargs: "3", raising=False
    )

    cleanup = _prepared(managed).inspect_for_cleanup()

    assert cleanup.new_commit_count is None
    assert cleanup.reasons == (
        "its whole checkout (the commit it started from is missing locally)",
    )
