from __future__ import annotations

import os
from pathlib import Path

from pydantic import JsonValue
import pytest

from vibe.app_server import _open_options
from vibe.app_server._open_options import (
    admissible_roots,
    load_open_options,
    opens_with_options,
    save_open_options,
    without_withdrawn_roots,
)
from vibe.app_server.protocol import SessionOptions
from vibe.core.trusted_folders import TrustedFoldersManager

_OWNER: dict[str, JsonValue] = {"entrypoint": "desktop", "userId": "u-1"}
_OTHER: dict[str, JsonValue] = {"entrypoint": "desktop", "userId": "u-2"}


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "session"
    directory.mkdir()
    (directory / "CURRENT").write_text("1")
    return directory


@pytest.fixture
def trust_store() -> TrustedFoldersManager:
    return TrustedFoldersManager()


def _folders(tmp_path: Path) -> tuple[Path, Path]:
    cwd, extra = tmp_path / "project", tmp_path / "extra"
    cwd.mkdir()
    extra.mkdir()
    return cwd.resolve(), extra.resolve()


def test_only_the_owner_that_saved_the_options_gets_them(
    session_dir: Path, tmp_path: Path, trust_store: TrustedFoldersManager
) -> None:
    cwd, extra = _folders(tmp_path)
    save_open_options(
        session_dir,
        _OWNER,
        SessionOptions(cwd=str(cwd), access_roots=[str(extra)], trust_workspace=True),
    )

    mine = load_open_options(session_dir, _OWNER, cwd, trust_store)
    theirs = load_open_options(session_dir, _OTHER, cwd, trust_store)

    assert mine is not None
    assert mine.access_roots == [str(extra)]
    assert mine.trust_workspace
    assert theirs is None


def test_what_a_client_may_not_choose_again_is_not_kept(
    session_dir: Path, tmp_path: Path, trust_store: TrustedFoldersManager
) -> None:
    cwd, _extra = _folders(tmp_path)
    save_open_options(
        session_dir,
        _OWNER,
        SessionOptions(
            cwd="/elsewhere",
            auto_approve=True,
            approval_policy="auto",
            agent="x",
            workspace_roots=[str(cwd)],
            trust_workspace=True,
        ),
    )

    loaded = load_open_options(session_dir, _OWNER, cwd, trust_store)

    assert loaded is not None
    assert loaded.cwd is None
    assert loaded.workspace_roots == []
    assert not loaded.auto_approve
    assert loaded.approval_policy is None
    assert loaded.agent is None
    assert not loaded.trust_workspace


def test_folders_gone_since_and_a_cwd_since_untrusted_are_dropped(
    session_dir: Path, tmp_path: Path, trust_store: TrustedFoldersManager
) -> None:
    cwd, extra = _folders(tmp_path)
    save_open_options(
        session_dir,
        _OWNER,
        SessionOptions(
            cwd=str(cwd), access_roots=[str(cwd), str(extra)], trust_workspace=True
        ),
    )
    extra.rmdir()
    trust_store.add_untrusted(cwd)

    loaded = load_open_options(session_dir, _OWNER, cwd, trust_store)

    assert loaded is not None
    assert loaded.access_roots == [str(cwd)]
    assert not loaded.trust_workspace


def test_a_folder_that_cannot_be_checked_is_dropped(
    session_dir: Path,
    tmp_path: Path,
    trust_store: TrustedFoldersManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd, extra = _folders(tmp_path)
    save_open_options(
        session_dir,
        _OWNER,
        SessionOptions(cwd=str(cwd), access_roots=[str(extra)], trust_workspace=True),
    )
    is_dir = Path.is_dir

    def refuse(path: Path) -> bool:
        if path == extra:
            raise PermissionError(13, "Permission denied", str(path))
        return is_dir(path)

    monkeypatch.setattr(Path, "is_dir", refuse)
    monkeypatch.setattr("os.path.isdir", lambda path: Path(path) != extra)

    loaded = load_open_options(session_dir, _OWNER, cwd, trust_store)

    assert loaded is not None
    assert loaded.access_roots == []
    assert loaded.trust_workspace


def test_a_session_folder_that_cannot_be_checked_saves_nothing(
    session_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path) -> bool:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(Path, "is_file", refuse)

    save_open_options(session_dir, _OWNER, SessionOptions(trust_workspace=True))

    assert not (session_dir / "open_options.json").exists()


def test_unreadable_or_missing_options_open_as_before(
    session_dir: Path, tmp_path: Path, trust_store: TrustedFoldersManager
) -> None:
    cwd, _extra = _folders(tmp_path)

    missing = load_open_options(session_dir, _OWNER, cwd, trust_store)
    (session_dir / "open_options.json").write_text("{not json")
    unreadable = load_open_options(session_dir, _OWNER, cwd, trust_store)

    assert missing is None
    assert unreadable is None


def test_a_session_not_stored_yet_saves_nothing(tmp_path: Path) -> None:
    session_dir = tmp_path / "unstored"
    session_dir.mkdir()

    save_open_options(session_dir, _OWNER, SessionOptions(trust_workspace=True))

    assert not (session_dir / "open_options.json").exists()


def test_an_open_that_says_where_it_stands_states_every_option() -> None:
    assert opens_with_options(SessionOptions(cwd="/repo", trust_workspace=False))
    assert opens_with_options(SessionOptions(workdir="/repo"))
    assert not opens_with_options(SessionOptions())
    assert not opens_with_options(SessionOptions(trust_workspace=True))


def test_admissible_roots_keep_readable_folders_and_never_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd, extra = _folders(tmp_path)
    locked = (tmp_path / "locked").resolve()
    locked.mkdir()
    broken = str(tmp_path / "broken")
    realpath = os.path.realpath
    access = os.access

    def refuse(path: str, *args: object, **kwargs: object) -> str:
        if path == broken:
            raise OSError(5, "Input/output error", path)
        return realpath(path, *args, **kwargs)

    monkeypatch.setattr("os.path.realpath", refuse)
    # Stubbed rather than chmod-ed: root reads any folder.
    monkeypatch.setattr(
        "os.access", lambda path, mode: Path(path) != locked and access(path, mode)
    )
    kept = admissible_roots(
        [
            str(cwd),
            broken,
            str(locked),
            str(tmp_path / "missing"),
            str(extra),
            f"{extra}/.",
        ],
        besides=[str(cwd)],
    )

    assert kept == (extra,)


def test_trust_and_access_roots_stay_bound_to_the_granted_folder_or_checkout(
    session_dir: Path, tmp_path: Path, trust_store: TrustedFoldersManager
) -> None:
    cwd, extra = _folders(tmp_path)
    sub = (cwd / "sub").resolve()
    sub.mkdir()
    other = (tmp_path / "other").resolve()
    other.mkdir()
    worktree = (tmp_path / "wt").resolve()
    worktree.mkdir()
    save_open_options(
        session_dir,
        _OWNER,
        SessionOptions(
            cwd=str(cwd),
            workspace_roots=[str(extra)],
            access_roots=[str(extra)],
            trust_workspace=True,
            instructions="keep",
        ),
    )

    in_sub = load_open_options(session_dir, _OWNER, sub, trust_store)
    in_parent = load_open_options(session_dir, _OWNER, cwd.parent, trust_store)
    in_other = load_open_options(session_dir, _OWNER, other, trust_store)
    in_worktree = load_open_options(
        session_dir, _OWNER, worktree, trust_store, checkouts=[str(cwd)]
    )

    assert in_sub is not None and in_sub.trust_workspace
    assert in_sub.access_roots == [str(extra)]
    assert in_parent is not None and not in_parent.trust_workspace
    assert in_parent.access_roots == []
    assert in_other is not None and not in_other.trust_workspace
    assert in_other.access_roots == []
    assert in_other.workspace_roots == [str(extra)]
    assert in_other.instructions == "keep"
    assert in_worktree is not None and in_worktree.trust_workspace
    assert in_worktree.access_roots == [str(extra)]


def test_saved_options_without_cwd_fail_closed_for_trust(
    session_dir: Path, tmp_path: Path, trust_store: TrustedFoldersManager
) -> None:
    cwd, extra = _folders(tmp_path)
    save_open_options(
        session_dir,
        _OWNER,
        SessionOptions(access_roots=[str(extra)], trust_workspace=True),
    )

    loaded = load_open_options(session_dir, _OWNER, cwd, trust_store)

    assert loaded is not None
    assert not loaded.trust_workspace
    assert loaded.access_roots == []


def test_a_withdrawn_folder_and_folders_around_it_are_dropped_not_those_inside(
    session_dir: Path, tmp_path: Path, trust_store: TrustedFoldersManager
) -> None:
    # Prepare: a session Desktop saved with its old shared attachments folder,
    # the folder holding it, its own attachments folder inside it, and an
    # unrelated folder, as workspace and access roots.
    cwd, extra = _folders(tmp_path)
    user_data = (tmp_path / "user-data").resolve()
    shared = user_data / "code-attachments"
    own = shared / "session-a"
    own.mkdir(parents=True)
    roots = [str(shared), str(user_data), str(own), str(extra)]
    save_open_options(
        session_dir,
        _OWNER,
        SessionOptions(
            cwd=str(cwd),
            workspace_roots=roots,
            access_roots=roots,
            trust_workspace=True,
        ),
    )

    # Do: the server opens it for a client that withdrew the shared folder,
    # named as the client spells it.
    loaded = load_open_options(
        session_dir, _OWNER, cwd, trust_store, withdrawn=[f"{shared}/."]
    )
    unchanged = load_open_options(session_dir, _OWNER, cwd, trust_store)

    # Assert: the shared folder and its parent are gone; the session's own
    # folder and the unrelated one stay, and nothing else changes.
    assert loaded is not None
    assert loaded.workspace_roots == [str(own), str(extra)]
    assert loaded.access_roots == [str(own), str(extra)]
    assert loaded.trust_workspace
    assert unchanged is not None
    assert unchanged.workspace_roots == roots


def test_admissible_roots_ignore_a_withdrawn_folder_that_cannot_be_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cwd, extra = _folders(tmp_path)
    broken = str(tmp_path / "broken")
    realpath = os.path.realpath

    def refuse(path: str, *args: object, **kwargs: object) -> str:
        if path == broken:
            raise OSError(5, "Input/output error", path)
        return realpath(path, *args, **kwargs)

    monkeypatch.setattr("os.path.realpath", refuse)

    assert admissible_roots([str(extra)], withdrawn=[broken]) == (extra,)


def test_admissible_roots_ignore_a_relative_or_empty_withdrawn_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: the server stands in a folder that holds a saved root.
    _cwd, extra = _folders(tmp_path)
    monkeypatch.chdir(extra.parent)

    # Do / Assert: neither "" nor a relative name withdraws it, though both
    # would resolve to the server's own folder or one inside it.
    assert admissible_roots([str(extra)], withdrawn=["", ".", extra.name]) == (extra,)


def test_a_record_saved_anew_drops_withdrawn_folders_and_keeps_the_rest_as_saved(
    tmp_path: Path,
) -> None:
    # Prepare: options naming the shared folder, a folder inside it, and a
    # folder that does not exist (yet).
    shared = (tmp_path / "code-attachments").resolve()
    own = shared / "session-a"
    own.mkdir(parents=True)
    missing = str(tmp_path / "missing")
    roots = [str(shared), str(own), missing]
    options = SessionOptions(workspace_roots=roots, access_roots=roots)

    # Do
    kept = without_withdrawn_roots(options, [str(shared)])

    # Assert: only the shared folder goes; nothing else is checked.
    assert kept.workspace_roots == [str(own), missing]
    assert kept.access_roots == [str(own), missing]
    assert without_withdrawn_roots(options, []) is options


def test_save_open_options_writes_for_target_session_and_skips_unsaved(
    tmp_path: Path, trust_store: TrustedFoldersManager
) -> None:
    cwd, ws = _folders(tmp_path)
    acc = (tmp_path / "acc").resolve()
    acc.mkdir()
    d = tmp_path / "t"
    (d / "target").mkdir(parents=True)
    o = SessionOptions(cwd=str(cwd), workspace_roots=[str(ws)], access_roots=[str(acc)])
    save_open_options(d, _OWNER, o)
    assert not (d / "open_options.json").exists()
    (d / "target" / "session.json").write_text("{}")
    save_open_options(d, _OWNER, o)
    got = load_open_options(d, _OWNER, cwd, trust_store)
    assert got and got.workspace_roots == [str(ws)] and got.access_roots == [str(acc)]


def test_save_open_options_skips_absent_defaults_revokes_existing_and_skips_unchanged(
    session_dir: Path,
    tmp_path: Path,
    trust_store: TrustedFoldersManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd, _extra = _folders(tmp_path)
    target = session_dir / "open_options.json"
    writes = 0
    real_write = _open_options.atomic_write_bytes

    def count_write(path: Path, data: bytes) -> None:
        nonlocal writes
        writes += 1
        real_write(path, data)

    monkeypatch.setattr(_open_options, "atomic_write_bytes", count_write)
    save_open_options(session_dir, _OWNER, SessionOptions(cwd=str(cwd)))
    assert not target.exists() and writes == 0

    trusted = SessionOptions(cwd=str(cwd), trust_workspace=True)
    save_open_options(session_dir, _OWNER, trusted)
    save_open_options(session_dir, _OWNER, trusted)
    assert target.exists() and writes == 1

    save_open_options(session_dir, _OWNER, SessionOptions(cwd=str(cwd)))
    save_open_options(session_dir, _OWNER, SessionOptions(cwd=str(cwd)))
    loaded = load_open_options(session_dir, _OWNER, cwd, trust_store)
    assert target.exists() and writes == 2
    assert loaded is not None and not loaded.trust_workspace
