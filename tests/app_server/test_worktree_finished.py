from __future__ import annotations

import json
from pathlib import Path

from git import Repo
import pytest

from vibe.app_server._storage_usage.removal import finished_worktrees
from vibe.app_server._worktree_cleanup import WorktreeCleanup
from vibe.app_server._worktree_finished import session_finished
from vibe.core.git.worktree import ManagedWorktree, WorktreeRepository
from vibe.core.paths import WORKTREES_DIR


def _meta(archived_at: str | None) -> str:
    return json.dumps({
        "session_id": "session-a",
        "start_time": "2026-10-12T09:00:00+00:00",
        "end_time": None,
        "git_commit": None,
        "git_branch": None,
        "environment": {},
        "username": "tester",
        "archived_at": archived_at,
    })


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        (None, True),
        (_meta("2026-10-12T10:00:00+00:00"), True),
        (_meta(None), False),
        ("{not json", False),
        ("", False),
    ],
    ids=["missing", "archived", "active", "corrupt", "no-meta"],
)
def test_a_session_is_finished_once_deleted_or_archived(
    tmp_path: Path, meta: str | None, expected: bool
) -> None:
    """*Prepare*: A session folder that is gone, archived, active, has an
    unreadable ``meta.json``, or has none.
    *Do*: Ask whether it is finished.
    *Assert*: Only a deleted or an archived session is; an unreadable one
    keeps its worktree.
    """
    # Prepare
    session_dir = tmp_path / "session-a"
    if meta is not None:
        session_dir.mkdir()
        if meta:
            (session_dir / "meta.json").write_text(meta)

    # Do
    finished = session_finished(session_dir)

    # Assert
    assert finished is expected


def test_an_archived_sessions_worktree_is_finished_for_the_reaper_and_the_refresh(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A managed worktree whose only session is archived on disk.
    *Do*: Ask the refresh which worktrees of that session are finished, then
    let the reaper, with its default rule, handle the worktree.
    *Assert*: The refresh names the worktree, and the reaper removes it.
    """
    # Prepare
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = Repo.init(repo_root, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (repo_root / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="done")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    session_dir = tmp_path / "sessions" / "session-a"
    session_dir.mkdir(parents=True)
    (session_dir / "meta.json").write_text(_meta("2026-10-12T10:00:00+00:00"))
    managed.hold("session-a", session_dir=session_dir)
    managed.release_holder("session-a")
    reaper = WorktreeCleanup(retry_delays=())

    # Do
    named = finished_worktrees(["session-a"], WORKTREES_DIR.path)
    reaper.schedule(worktree.root)
    idle = reaper.wait_idle(timeout=30)

    # Assert
    assert named == [WORKTREES_DIR.path / managed.claim.bucket / managed.claim.name]
    assert idle
    assert not worktree.root.exists()
