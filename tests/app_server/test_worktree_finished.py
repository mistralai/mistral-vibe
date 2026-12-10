from __future__ import annotations

import json
from pathlib import Path

from git import Repo
import pytest

from vibe.app_server._storage_usage.removal import finished_worktrees
from vibe.app_server._worktree_cleanup import WorktreeCleanup
from vibe.app_server._worktree_finished import (
    configured_session_root,
    session_finished,
    unattached_worktree_finished,
)
from vibe.core.git.worktree import ManagedWorktree, WorktreeRepository
from vibe.core.paths import SESSION_LOG_DIR, VIBE_HOME, WORKTREES_DIR


def _meta(
    archived_at: str | None,
    *,
    working_directory: str | None = None,
    worktrees: list[dict[str, str]] | None = None,
) -> str:
    payload: dict[str, object] = {
        "session_id": "session-a",
        "start_time": "2026-10-12T09:00:00+00:00",
        "end_time": None,
        "git_commit": None,
        "git_branch": None,
        "environment": (
            {}
            if working_directory is None
            else {"working_directory": working_directory}
        ),
        "username": "tester",
        "archived_at": archived_at,
    }
    if worktrees is not None:
        payload["worktrees"] = worktrees
    return json.dumps(payload)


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


def _write_unified_session(
    root: Path,
    session_id: str,
    *,
    archived_at: str | None = None,
    working_directory: Path | None = None,
    worktree_paths: tuple[Path, ...] = (),
) -> Path:
    session_dir = root / "unified" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "meta.json").write_text(
        _meta(
            archived_at,
            working_directory=None
            if working_directory is None
            else str(working_directory),
            worktrees=[{"path": str(path)} for path in worktree_paths],
        )
    )
    return session_dir


def test_unattached_worktree_finished_checks_active_sessions_cwd_and_worktrees(
    tmp_path: Path, config_dir: Path
) -> None:
    wt = tmp_path / "wt"
    subdir = wt / "nested" / "pkg"
    sibling = tmp_path / "wt-2"
    subdir.mkdir(parents=True)
    sibling.mkdir()

    assert unattached_worktree_finished(wt) is True

    _write_unified_session(SESSION_LOG_DIR.path, "sibling", working_directory=sibling)
    _write_unified_session(
        SESSION_LOG_DIR.path,
        "archived",
        archived_at="2026-10-12T10:00:00+00:00",
        working_directory=wt,
    )
    assert unattached_worktree_finished(wt) is True

    active_cwd = _write_unified_session(
        SESSION_LOG_DIR.path, "active-cwd", working_directory=subdir
    )
    assert unattached_worktree_finished(wt) is False
    (active_cwd / "meta.json").write_text(
        _meta("2026-10-12T10:00:00+00:00", working_directory=str(subdir))
    )
    assert unattached_worktree_finished(wt) is True

    _write_unified_session(
        SESSION_LOG_DIR.path,
        "active-entered",
        working_directory=sibling,
        worktree_paths=(wt,),
    )
    assert unattached_worktree_finished(wt) is False


def test_unattached_worktree_finished_checks_custom_roots_and_fails_closed_on_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    wt = tmp_path / "wt"
    wt.mkdir()
    custom_root = tmp_path / "custom-sessions"
    _write_unified_session(custom_root, "custom-active", working_directory=wt)
    assert unattached_worktree_finished(wt, session_roots=(custom_root,)) is False

    unreadable_root = tmp_path / "not-a-dir-root"
    unreadable_root.mkdir()
    (unreadable_root / "unified").write_text("not a directory")
    assert unattached_worktree_finished(wt, session_roots=(unreadable_root,)) is False

    child_only = tmp_path / "child-only"
    (child_only / "unified" / "child-abc").mkdir(parents=True)
    assert unattached_worktree_finished(wt, session_roots=(child_only,)) is True

    corrupt_root = tmp_path / "corrupt"
    corrupt_dir = corrupt_root / "unified" / "bad-json"
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "meta.json").write_text("{not json")
    assert unattached_worktree_finished(wt, session_roots=(corrupt_root,)) is False

    non_dict_root = tmp_path / "non-dict"
    non_dict_dir = non_dict_root / "unified" / "list-json"
    non_dict_dir.mkdir(parents=True)
    (non_dict_dir / "meta.json").write_text("[]")
    assert unattached_worktree_finished(wt, session_roots=(non_dict_root,)) is False

    perm_root = tmp_path / "perm-error"
    perm_dir = perm_root / "unified" / "locked-meta"
    perm_dir.mkdir(parents=True)
    meta_file = perm_dir / "meta.json"
    meta_file.write_text(_meta(None))
    real_read_text = Path.read_text

    def fail_read(self: Path, *args: object, **kwargs: object) -> str:
        if self == meta_file:
            raise PermissionError("sharing violation")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", fail_read)
    assert unattached_worktree_finished(wt, session_roots=(perm_root,)) is False
    monkeypatch.setattr(Path, "read_text", real_read_text)

    class _FailingEntry:
        path = str(perm_dir)

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            raise PermissionError("stat failed")

    class _FailingScan:
        def __enter__(self) -> list[_FailingEntry]:
            return [_FailingEntry()]

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(os, "scandir", lambda _p: _FailingScan())
    assert unattached_worktree_finished(wt, session_roots=(child_only,)) is False


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_the_configured_session_root_is_read_from_a_config_saved_with_a_bom(
    tmp_path: Path, encoding: str
) -> None:
    """*Prepare*: A ``config.toml`` with a session ``save_dir``, saved in UTF-8,
    with a UTF-8 BOM, or as UTF-16, as Windows tools write it.
    *Do*: Read the configured session root.
    *Check*: It is the ``save_dir``.
    """
    save_dir = tmp_path / "sessions"
    (VIBE_HOME.path / "config.toml").write_bytes(
        f"[session_logging]\nsave_dir = {json.dumps(str(save_dir))}\n".encode(encoding)
    )

    assert configured_session_root() == save_dir.resolve()


def test_an_undecodable_config_still_fails_to_give_a_session_root() -> None:
    """*Prepare*: A ``config.toml`` that is neither UTF-8 nor marked by a BOM.
    *Do*: Read the configured session root.
    *Check*: It raises, as before, rather than reporting no custom root: the
    worktree cleanup must not miss sessions saved there.
    """
    (VIBE_HOME.path / "config.toml").write_bytes(
        '[session_logging]\nsave_dir = "\u00e9t\u00e9"\n'.encode("cp1252")
    )

    with pytest.raises(UnicodeDecodeError):
        configured_session_root()
