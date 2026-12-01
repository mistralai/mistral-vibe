from __future__ import annotations

from pathlib import Path
from typing import Any

from git import Repo
import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server._worktree_session import overlaps, session_harness_files
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.git.worktree import WorktreeRepository
from vibe.core.tools.manager import ToolManager


def _init_repo(root: Path) -> None:
    repo = Repo.init(root, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (root / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    repo.close()


def test_access_roots_are_writable_but_never_opened_as_projects(tmp_path: Path) -> None:
    cwd, other = tmp_path / "cwd", tmp_path / "other"
    cwd.mkdir()
    other.mkdir()

    files = session_harness_files(
        HarnessFilesManager(sources=("user", "project")),
        cwd,
        [],
        [other, cwd, cwd / ".." / "other"],
    )

    assert files.access_roots == (other.resolve(),)
    assert other.resolve() not in files.project_roots
    assert other.resolve() not in files.writable_roots


def test_a_worktree_session_leaves_out_the_checkout_it_was_made_from(
    tmp_path: Path,
) -> None:
    repo, other = tmp_path / "repo", tmp_path / "other"
    repo.mkdir()
    other.mkdir()
    (repo / "sub").mkdir()
    _init_repo(repo)
    with WorktreeRepository.open(repo) as repository:
        worktree = repository.prepare_auto(suggested_name="feature")

    files = session_harness_files(
        HarnessFilesManager(sources=("user",)),
        worktree.root,
        [],
        [repo, repo / "sub", other],
    )

    assert files.access_roots == (other.resolve(),)


def test_entering_a_worktree_drops_the_access_roots_in_its_checkout(
    tmp_path: Path,
) -> None:
    repo, other = (tmp_path / "repo").resolve(), (tmp_path / "other").resolve()
    (repo / "frontend").mkdir(parents=True)
    (repo / "backend").mkdir()
    other.mkdir()
    _init_repo(repo)
    with WorktreeRepository.open(repo) as repository:
        worktree = repository.prepare_auto(suggested_name="feature").root.resolve()
    files = session_harness_files(
        HarnessFilesManager(sources=("user",)),
        repo / "frontend",
        [],
        [repo / "backend", other],
    )
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=repo / "frontend",
        harness_files=files,
    )

    manager.move_to(worktree, [worktree])
    tool = manager.get("write_file")

    assert tool.harness_files.access_roots == (other,)
    assert not tool.workspace.allows(repo / "backend" / "a.txt")
    assert tool.workspace.allows(other / "a.txt")


def test_tools_follow_the_widened_roots_they_read(tmp_path: Path) -> None:
    cwd, scratch, attachments = (
        (tmp_path / name).resolve() for name in ("cwd", "scratch", "attachments")
    )
    for folder in (cwd, scratch, attachments):
        folder.mkdir()
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=cwd,
        harness_files=HarnessFilesManager(sources=("user",), writable_roots=(scratch,)),
    )
    widened: tuple[Path, ...] = ()
    manager.follow_widened_roots(lambda: widened)
    before = manager.get("write_file")

    widened = (attachments,)
    after = manager.get("write_file")

    assert not before.workspace.allows(attachments / "a.png")
    assert after.workspace.allows(attachments / "a.png")
    assert after.workspace.allows(scratch / "a.txt")


def _monorepo_worktree(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo, other = (tmp_path / "repo").resolve(), (tmp_path / "other").resolve()
    for folder in ("frontend", "backend"):
        (repo / folder).mkdir(parents=True)
        (repo / folder / "file.txt").write_text(f"{folder}\n")
    other.mkdir()
    _init_repo(repo)
    git = Repo(repo)
    git.index.add(["frontend/file.txt", "backend/file.txt"])
    git.index.commit("folders")
    git.close()
    with WorktreeRepository.open(repo) as repository:
        worktree = repository.prepare_auto(suggested_name="feature").root.resolve()
    return repo, worktree, other


def test_a_worktree_session_writes_the_worktrees_copy_of_a_folder_in_its_checkout(
    tmp_path: Path,
) -> None:
    repo, worktree, other = _monorepo_worktree(tmp_path)

    files = session_harness_files(
        HarnessFilesManager(sources=("user",)),
        worktree / "frontend",
        [],
        [repo / "backend", other],
    )

    assert files.access_roots == (worktree / "backend", other)


def test_leaving_a_worktree_takes_its_folders_back_to_the_checkout(
    tmp_path: Path,
) -> None:
    repo, worktree, other = _monorepo_worktree(tmp_path)

    files = session_harness_files(
        HarnessFilesManager(sources=("user",)),
        repo / "frontend",
        [],
        [worktree / "backend", other],
    )

    assert files.access_roots == (repo / "backend", other)


def test_entering_a_worktree_moves_a_folder_of_its_checkout_into_it(
    tmp_path: Path,
) -> None:
    repo, worktree, other = _monorepo_worktree(tmp_path)
    files = session_harness_files(
        HarnessFilesManager(sources=("user",)),
        repo / "frontend",
        [],
        [repo / "backend", other],
    )
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=repo / "frontend",
        harness_files=files,
    )

    manager.move_to(worktree / "frontend", [worktree / "frontend"])
    tool = manager.get("write_file")

    assert tool.workspace.allows(worktree / "backend" / "a.txt")
    assert not tool.workspace.allows(repo / "backend" / "a.txt")


def test_a_tool_built_while_the_roots_widen_is_built_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd, attachments = (
        (tmp_path / "cwd").resolve(),
        (tmp_path / "attachments").resolve(),
    )
    for folder in (cwd, attachments):
        folder.mkdir()
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    manager = ToolManager(lambda: orchestrator.config, defer_mcp=True, cwd=cwd)
    widened: tuple[Path, ...] = ()
    manager.follow_widened_roots(lambda: widened)
    tool_class = manager.available_tools["write_file"]
    build = tool_class.from_config
    widening = True

    def build_while_widening(*args: Any, **kwargs: Any) -> Any:
        nonlocal widened, widening
        if widening:
            widening = False
            widened = (attachments,)
            manager.get("write_file")
        return build(*args, **kwargs)

    monkeypatch.setattr(tool_class, "from_config", build_while_widening)
    manager.get("write_file")

    assert manager.get("write_file").workspace.allows(attachments / "a.png")


def test_overlaps_expands_user_paths_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A checkout under the user's home directory, and an
        unresolvable path.
    *Do*: Check ``overlaps`` with ``~`` paths and with resolve failures.
    *Assert*: ``~`` paths overlapping the checkout are caught, non-overlapping
        ``~`` paths are allowed, and resolve errors fail closed.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    checkout = (tmp_path / "repo").resolve()
    (checkout / "sub").mkdir(parents=True)
    (tmp_path / "other").mkdir()

    assert overlaps(Path("~/repo"), checkout)
    assert overlaps(Path("~/repo/sub"), checkout)
    assert overlaps(Path("~"), checkout)
    assert not overlaps(Path("~/other"), checkout)
    assert overlaps(Path("/tmp/foo\x00bar"), checkout)

    for error in (OSError("unreadable"), RuntimeError("symlink loop")):
        with monkeypatch.context() as failing:

            def fail(
                _self: Path, *, strict: bool = False, _err: Exception = error
            ) -> Path:
                raise _err

            failing.setattr(Path, "resolve", fail)
            assert overlaps(Path("/unresolvable"), checkout)
