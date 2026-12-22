from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import time
from typing import Any

from git import Repo
import pytest

from tests.app_server.storage_usage._tree import Tree, age, write
from tests.stubs.worktree_snapshots import snapshot_ref
from vibe.app_server._storage_usage import attribution, cleanup
from vibe.app_server._storage_usage.cleanup import CleanRequest, clean
from vibe.core.git.worktree import (
    ManagedWorktree,
    WorktreeRelease,
    WorktreeReleaseOutcome,
    WorktreeRepository,
)
from vibe.core.paths import WORKTREES_DIR

_BUCKET = "repo-0123456789ab"


@pytest.fixture(autouse=True)
def _no_reservation_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 0)


def _request(
    tree: Tree, *, worktrees: tuple[str, ...] = (), folders: tuple[str, ...] = ()
) -> CleanRequest:
    return CleanRequest(
        worktrees_root=tree.worktrees_root,
        session_roots=(tree.sessions_root,),
        worktree_ids=worktrees,
        folder_ids=folders,
    )


def _reasons(response: object) -> dict[str, str]:
    return {item.id: item.reason for item in response.kept}  # type: ignore[attr-defined]


def test_an_unknown_folder_in_a_bucket_is_removed(tree: Tree) -> None:
    """*Prepare*: A build cache folder in a worktree bucket, no claim, no .git.
    *Do*: Clean it.
    *Assert*: Removed, and nothing else in the bucket is touched.
    """
    # Prepare
    write(tree.worktrees_root / _BUCKET / ".cargo-target" / "lib", 1_000)
    tree.worktree("kept", sessions=["s"])

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/.cargo-target",)))

    # Assert
    assert response.removed == [f"{_BUCKET}/.cargo-target"]
    assert not (tree.worktrees_root / _BUCKET / ".cargo-target").exists()
    assert (tree.worktrees_root / _BUCKET / "kept").is_dir()


def test_a_folder_is_deleted_only_once_the_prune_lock_is_released(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An unknown folder; the trash's delete records whether the
    prune lock, which attaching a session to a worktree waits on, is held.
    *Do*: Clean it.
    *Assert*: Under the lock it is only moved to the trash; the delete runs
    after the lock is released.
    """
    # Prepare
    write(tree.worktrees_root / _BUCKET / ".cargo-target" / "lib", 1_000)
    held = False
    real_lock = cleanup.worktree_prune_lock

    @contextmanager
    def watched_lock() -> Iterator[None]:
        nonlocal held
        with real_lock():
            held = True
            try:
                yield
            finally:
                held = False

    deletes: list[bool] = []
    real_empty = cleanup.ManagedWorktree.empty_trash

    def watched_empty() -> None:
        deletes.append(held)
        real_empty()

    monkeypatch.setattr(cleanup, "worktree_prune_lock", watched_lock)
    monkeypatch.setattr(cleanup.ManagedWorktree, "empty_trash", watched_empty)

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/.cargo-target",)))

    # Assert
    assert response.removed == [f"{_BUCKET}/.cargo-target"]
    assert deletes == [False]
    trash = tree.worktrees_root / ".trash"
    assert not trash.exists() or not any(trash.iterdir())


def test_a_claimed_worktree_is_never_removed_as_a_folder_or_a_worktree(
    tree: Tree,
) -> None:
    """*Prepare*: A worktree whose claim names a session that still exists.
    *Do*: Ask to clean it both as an unknown folder and as a leftover worktree.
    *Assert*: Kept as claimed both times; the folder is untouched.
    """
    # Prepare
    tree.session("alive")
    path = tree.worktree("busy", sessions=["alive"])
    item = f"{_BUCKET}/busy"

    # Do
    response = clean(_request(tree, worktrees=(item,), folders=(item,)))

    # Assert
    assert response.removed == []
    assert [kept.reason for kept in response.kept] == ["claimed", "claimed"]
    assert path.is_dir()


def test_a_folder_with_a_git_file_is_not_an_unknown_folder(tree: Tree) -> None:
    """*Prepare*: An unclaimed folder with a .git file: maybe a worktree.
    *Do*: Clean it as an unknown folder.
    *Assert*: Refused as unsafe.
    """
    # Prepare
    path = tree.worktree("stray", claim=False)

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/stray",)))

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/stray": "unsafe"}
    assert path.is_dir()


@pytest.mark.parametrize(
    "item",
    [
        "../outside",
        f"{_BUCKET}/../../outside",
        f"{_BUCKET}/..",
        f"{_BUCKET}/a/b",
        ".claims/x",
        ".trash/x",
        f"{_BUCKET}/.claims",
        "not-a-bucket/x",
        f"{_BUCKET}\\x",
    ],
)
def test_an_id_that_could_name_a_path_outside_a_bucket_is_refused(
    tree: Tree, item: str
) -> None:
    """*Prepare*: A folder beside the worktrees root.
    *Do*: Clean ids that try to reach it or a reserved folder.
    *Assert*: Each refused; nothing outside is removed.
    """
    # Prepare
    write(tree.home / "outside" / "precious", 10)
    write(tree.worktrees_root / _BUCKET / "a" / "b" / "f", 10)

    # Do
    response = clean(_request(tree, folders=(item,), worktrees=(item,)))

    # Assert
    assert response.removed == []
    assert set(_reasons(response).values()) <= {"unsafe", "not_found"}
    assert (tree.home / "outside" / "precious").exists()


def test_a_symlink_in_a_bucket_is_never_followed(tree: Tree) -> None:
    """*Prepare*: A bucket entry that is a symlink to a folder outside the root,
    and a real unknown folder holding a symlink to another outside folder.
    *Do*: Clean both.
    *Assert*: The symlink entry is refused; the real folder goes without the
    target of the symlink it held.
    """
    # Prepare
    write(tree.home / "outside" / "precious", 10)
    write(tree.home / "elsewhere" / "precious", 10)
    bucket = tree.worktrees_root / _BUCKET
    bucket.mkdir(parents=True)
    (bucket / "link").symlink_to(tree.home / "outside", target_is_directory=True)
    write(bucket / "real" / "f", 10)
    (bucket / "real" / "escape").symlink_to(
        tree.home / "elsewhere", target_is_directory=True
    )

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/link", f"{_BUCKET}/real")))

    # Assert
    assert response.removed == [f"{_BUCKET}/real"]
    assert _reasons(response) == {f"{_BUCKET}/link": "unsafe"}
    assert (tree.home / "outside" / "precious").exists()
    assert (tree.home / "elsewhere" / "precious").exists()


def test_a_bucket_that_is_a_symlink_is_refused(tree: Tree) -> None:
    """*Prepare*: A bucket that is a symlink to a folder outside the root.
    *Do*: Clean a folder through it.
    *Assert*: Refused; the folder outside stays.
    """
    # Prepare
    write(tree.home / "outside" / "inner" / "precious", 10)
    tree.worktrees_root.mkdir(parents=True)
    (tree.worktrees_root / _BUCKET).symlink_to(
        tree.home / "outside", target_is_directory=True
    )

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/inner",)))

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/inner": "unsafe"}
    assert (tree.home / "outside" / "inner" / "precious").exists()


def test_a_folder_an_open_session_works_in_is_kept(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An unknown folder that an open session's working directory is in.
    *Do*: Clean it.
    *Assert*: Kept as in use.
    """
    # Prepare
    folder = tree.worktrees_root / _BUCKET / "scratch"
    write(folder / "f", 10)
    tree.session("open", cwd=folder / "sub")
    monkeypatch.setattr(cleanup.live, "open_sessions", lambda roots: {"open"})

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/scratch",)))

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/scratch": "in_use"}
    assert folder.is_dir()


def test_a_folder_younger_than_a_reservation_is_kept(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An empty unclaimed folder made a moment ago, like a new
    worktree's reservation before its claim is written.
    *Do*: Clean it with the real grace period.
    *Assert*: Kept as in use.
    """
    # Prepare
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    folder = tree.worktrees_root / _BUCKET / "new-worktree"
    folder.mkdir(parents=True)
    os.utime(folder, (time.time(), time.time()))

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/new-worktree",)))

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/new-worktree": "in_use"}
    assert folder.is_dir()


def _init_repo(root: Path) -> Repo:
    repo = Repo.init(root, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (root / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    return repo


def test_an_unclaimed_worktree_is_removed_and_its_work_saved_to_a_ref(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A real managed worktree whose only session folder is gone,
    with an uncommitted file.
    *Do*: Clean it.
    *Assert*: Removed through the reap path, the work saved to a ref.
    """
    # Prepare
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="gone")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("gone", session_dir=tmp_path / "sessions" / "gone")
    managed.release_holder("gone")
    (worktree.root / "notes.txt").write_text("unsaved\n")
    item = f"{managed.claim.bucket}/{managed.claim.name}"

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(item,),
            folder_ids=(),
        )
    )

    # Assert
    assert response.removed == [item]
    assert not worktree.root.exists()
    assert "notes.txt" in repo.git.show(
        "--stat", snapshot_ref(repo, managed.claim.name)
    )


def test_a_held_worktree_is_kept_in_use(tmp_path: Path, config_dir: Path) -> None:
    """*Prepare*: A managed worktree whose session folder is gone but whose
    holder (a live process) is still there.
    *Do*: Clean it.
    *Assert*: Kept as in use; the folder stays.
    """
    # Prepare
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="held")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("held", session_dir=tmp_path / "sessions" / "held")
    item = f"{managed.claim.bucket}/{managed.claim.name}"

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(item,),
            folder_ids=(),
        )
    )

    # Assert
    assert _reasons(response) == {item: "in_use"}
    assert worktree.root.is_dir()
    managed.release_holder("held")


def _corrupt_claim(tree: Tree, name: str) -> None:
    """A claim whose ``.removing`` holder is a symlink out of its folder: the
    release refuses it with ``WorktreeRecordError``.
    """
    holders = tree.worktrees_root / ".claims" / _BUCKET / name / "holders"
    holders.mkdir(parents=True)
    (holders / ".removing").symlink_to(tree.home / "elsewhere")


def test_a_corrupt_claim_is_kept_as_an_error_and_the_rest_still_goes(
    tree: Tree,
) -> None:
    """*Prepare*: A leftover worktree whose claim the release refuses, and an
    unknown folder.
    *Do*: Clean both.
    *Assert*: The worktree is kept with ``error``; the folder is removed.
    """
    # Prepare
    path = tree.worktree("corrupt", sessions=["gone"])
    _corrupt_claim(tree, "corrupt")
    write(tree.worktrees_root / _BUCKET / ".cache" / "lib", 10)

    # Do
    response = clean(
        _request(
            tree, worktrees=(f"{_BUCKET}/corrupt",), folders=(f"{_BUCKET}/.cache",)
        )
    )

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/corrupt": "error"}
    assert response.removed == [f"{_BUCKET}/.cache"]
    assert path.is_dir()


def _cargo_like(root: Path, crates: int) -> int:
    """A build tree shaped like a cargo ``target``: per crate a build script
    folder, an ``out`` folder and incremental session folders, all empty.
    The number of folders made.
    """
    made = 0
    for crate in range(crates):
        for folder in (
            root / "debug" / "build" / f"crate{crate}-0123456789abcdef" / "out",
            root / "debug" / "incremental" / f"crate{crate}-abc" / "s-1-x",
            root / "debug" / "incremental" / f"crate{crate}-abc" / "s-2-y",
            root / "debug" / ".fingerprint" / f"crate{crate}-0123456789abcdef",
        ):
            folder.mkdir(parents=True, exist_ok=True)
            made += 1
    (root / "debug" / "deps").mkdir(parents=True, exist_ok=True)
    return made


def test_a_build_writing_deep_inside_an_old_folder_keeps_it(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An unknown folder untouched for an hour, but a build just
    made a folder deep inside it.
    *Do*: Clean it with the real grace period.
    *Assert*: Kept as in use.
    """
    # Prepare
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    folder = tree.worktrees_root / _BUCKET / ".cargo-target"
    _cargo_like(folder, 20)
    age(folder, 3600)
    deep = folder / "debug" / "incremental" / "crate7-abc" / "s-3-z"
    deep.mkdir()

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/.cargo-target",)))

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/.cargo-target": "in_use"}
    assert deep.is_dir()


def test_the_freshness_check_never_follows_a_symlink(tree: Tree) -> None:
    """*Prepare*: An old folder holding a symlink to a folder changed just now.
    *Do*: Check whether it changed recently.
    *Assert*: It did not: what the symlink points to is never read.
    """
    # Prepare
    outside = tree.home / "elsewhere"
    outside.mkdir()
    folder = tree.worktrees_root / _BUCKET / ".cache"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "link").symlink_to(outside, target_is_directory=True)
    age(folder, 3600)
    (outside / "new").mkdir()

    # Do
    verdict = cleanup.freshness(folder, time.time())

    # Assert
    assert verdict is cleanup.Freshness.UNCHANGED


def test_a_folder_walk_reports_progress_and_stops_when_cancelled(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An old unknown folder with many entries and a cancel event set
    on the first progress callback.
    *Do*: Clean it with the real grace period.
    *Assert*: Progress reports ``checking`` with entries scanned, cancellation
    stops before removing, ``cancelled`` is True, and the folder stays intact.
    """
    # Prepare
    import threading

    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    monkeypatch.setattr(cleanup, "FRESHNESS_CHUNK_ENTRIES", 4)
    folder = tree.worktrees_root / _BUCKET / ".cargo-target"
    _cargo_like(folder, 20)
    age(folder, 3600)
    total_entries = sum(1 for _ in folder.rglob("*"))
    cancel = threading.Event()
    events: list[cleanup.CleanProgressEvent] = []

    def on_progress(event: cleanup.CleanProgressEvent) -> None:
        events.append(event)
        if event.entries_checked > 0:
            cancel.set()

    # Do
    response = clean(
        _request(tree, folders=(f"{_BUCKET}/.cargo-target",)),
        cancel=cancel,
        on_progress=on_progress,
    )

    # Assert
    assert response.cancelled is True
    assert response.removed == []
    assert response.kept == []
    assert folder.is_dir()
    checked = [
        e.entries_checked
        for e in events
        if e.phase == "checking"
        and e.item_id == f"{_BUCKET}/.cargo-target"
        and e.entries_checked > 0
    ]
    assert checked
    assert max(checked) < total_entries
    assert not any(e.phase == "removing" for e in events)


def test_cancelling_between_items_keeps_prior_removals_and_stops(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two old unknown folders; cancel as soon as the second starts.
    *Do*: Clean both.
    *Assert*: First folder is removed, second stays on disk, ``cancelled`` is True.
    """
    # Prepare
    import threading

    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 0)
    first = tree.worktrees_root / _BUCKET / "first"
    second = tree.worktrees_root / _BUCKET / "second"
    write(first / "a", 10)
    write(second / "b", 10)
    cancel = threading.Event()

    def on_progress(event: cleanup.CleanProgressEvent) -> None:
        if event.item_id == f"{_BUCKET}/second":
            cancel.set()

    # Do
    response = clean(
        _request(tree, folders=(f"{_BUCKET}/first", f"{_BUCKET}/second")),
        cancel=cancel,
        on_progress=on_progress,
    )

    # Assert
    assert response.cancelled is True
    assert response.removed == [f"{_BUCKET}/first"]
    assert response.kept == []
    assert not first.exists()
    assert second.is_dir()


def test_an_old_build_folder_of_thousands_of_folders_is_checked_and_removed(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An unknown folder shaped like a large cargo target, about
    6,000 folders, all untouched for an hour.
    *Do*: Clean it with the real grace period and record progress.
    *Assert*: Removed with no size/time cutoff, reporting checking, removing,
    and finishing phases.
    """
    # Prepare
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    folder = tree.worktrees_root / _BUCKET / ".cargo-target"
    made = _cargo_like(folder, 1_500)
    age(folder, 3600)
    checks: list[cleanup.Freshness] = []
    events: list[cleanup.CleanProgressEvent] = []
    real_freshness = cleanup.freshness

    def freshness(path: Path, now_s: float, **kwargs: object) -> cleanup.Freshness:
        result = real_freshness(path, now_s, **kwargs)  # type: ignore[arg-type]
        checks.append(result)
        return result

    monkeypatch.setattr(cleanup, "freshness", freshness)
    monkeypatch.setattr(
        cleanup.ManagedWorktree, "empty_trash", staticmethod(lambda: None)
    )

    # Do
    response = clean(
        _request(tree, folders=(f"{_BUCKET}/.cargo-target",)), on_progress=events.append
    )

    # Assert
    assert made >= 6_000
    assert checks == [cleanup.Freshness.UNCHANGED]
    assert response.cancelled is False
    assert response.removed == [f"{_BUCKET}/.cargo-target"]
    assert not folder.exists()
    phases = [e.phase for e in events]
    assert "checking" in phases
    assert "removing" in phases
    assert "finishing" in phases
    assert max(e.entries_checked for e in events) >= made


def test_a_new_worktree_no_session_joined_yet_is_kept(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A managed worktree claimed a moment ago that no session has
    joined, and one claimed long ago that none ever joined; a release that
    would remove either.
    *Do*: Clean both with the real grace period.
    *Assert*: The new one is kept as in use; the old one goes.
    """
    # Prepare
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    released: list[str] = []

    def release(self: ManagedWorktree, **_kwargs: object) -> WorktreeRelease:
        released.append(self.claim.name)
        return WorktreeRelease(WorktreeReleaseOutcome.REMOVED)

    monkeypatch.setattr(ManagedWorktree, "release", release)
    tree.worktree("new", claimed_at=datetime.now(UTC))
    tree.worktree("old")
    claims = tree.worktrees_root / ".claims" / _BUCKET
    age(claims / "old", 3600)

    # Do
    response = clean(_request(tree, worktrees=(f"{_BUCKET}/new", f"{_BUCKET}/old")))

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/new": "in_use"}
    assert response.removed == [f"{_BUCKET}/old"]
    assert released == ["old"]


def test_an_id_with_a_nul_byte_is_kept_unsafe_and_the_rest_still_goes(
    tree: Tree,
) -> None:
    """*Prepare*: An unknown folder, and ids carrying a NUL byte, which no
    path may hold.
    *Do*: Clean the NUL ids as a worktree and as a folder, with the folder.
    *Assert*: The NUL ids are kept as unsafe; the folder is removed.
    """
    # Prepare
    write(tree.worktrees_root / _BUCKET / ".cache" / "lib", 10)
    bad = f"{_BUCKET}/a\x00b"

    # Do
    response = clean(
        _request(tree, worktrees=(bad,), folders=(bad, f"{_BUCKET}/.cache"))
    )

    # Assert
    assert [(kept.id, kept.reason) for kept in response.kept] == [
        (bad, "unsafe"),
        (bad, "unsafe"),
    ]
    assert response.removed == [f"{_BUCKET}/.cache"]


def test_each_folder_is_checked_again_right_before_it_moves(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two old unknown folders, each check and move recorded.
    *Do*: Clean both.
    *Assert*: Each folder's deep check is followed by its own move, so a
    check is never one whole request stale by the time its folder moves.
    """
    # Prepare
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    bucket = tree.worktrees_root / "repo-0123456789ab"
    for name in ("first", "second"):
        write(bucket / name / "deep" / "lib", 10)
        age(bucket / name, 3600)
    events: list[str] = []
    real_freshness = cleanup.freshness
    real_remove = cleanup._remove_folder

    def freshness(path: Path, now_s: float, **kwargs: object) -> cleanup.Freshness:
        events.append(f"check {path.name}")
        return real_freshness(path, now_s, **kwargs)  # type: ignore[arg-type]

    def remove(root: Path, item: str, open_cwds: list[Path]) -> object:
        events.append(f"move {item.split('/')[1]}")
        return real_remove(root, item, open_cwds)

    monkeypatch.setattr(cleanup, "freshness", freshness)
    monkeypatch.setattr(cleanup, "_remove_folder", remove)

    # Do
    response = cleanup.clean(
        cleanup.CleanRequest(
            worktrees_root=tree.worktrees_root,
            session_roots=(),
            worktree_ids=(),
            folder_ids=("repo-0123456789ab/first", "repo-0123456789ab/second"),
        )
    )

    # Assert
    assert response.removed == ["repo-0123456789ab/first", "repo-0123456789ab/second"]
    assert events == ["check first", "move first", "check second", "move second"]


def test_open_session_working_directories_are_read_by_the_scan_parser(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An open session with a working directory, the scan's own
    session parser spied on.
    *Do*: Read the working directories of open sessions.
    *Assert*: The session's, read through ``attribution.read_session``.
    """
    # Prepare
    folder = tree.worktrees_root / _BUCKET / "scratch"
    folder.mkdir(parents=True)
    tree.session("open", cwd=folder)
    monkeypatch.setattr(cleanup.live, "open_sessions", lambda roots: {"open"})
    read: list[str] = []
    real = attribution.read_session

    def spy(session_id: str, path: Path) -> attribution.SessionFolder:
        read.append(session_id)
        return real(session_id, path)

    monkeypatch.setattr(cleanup, "read_session", spy)

    # Do
    cwds = cleanup._open_session_cwds((tree.sessions_root,))

    # Assert
    assert cwds == [folder.resolve()]
    assert read == ["open"]


def test_a_file_rewritten_in_place_deep_inside_an_old_folder_keeps_it(
    tree: Tree,
) -> None:
    """*Prepare*: An unknown folder whose every folder is an hour old, but a
    file deep inside was just rewritten in place (its folder's time does not
    move).
    *Do*: Check whether it changed recently.
    *Assert*: Changed.
    """
    # Prepare
    folder = tree.worktrees_root / _BUCKET / ".cargo-target"
    _cargo_like(folder, 20)
    deep = folder / "debug" / "incremental" / "crate7-abc" / "s-1-x" / "dep-graph.bin"
    deep.write_bytes(b"graph")
    age(folder, 3600)
    now = time.time()
    # A rewrite in place: the file's time moves, its folder's does not.
    with deep.open("r+b") as file:
        file.write(b"GRAPH")
    os.utime(deep, (now, now))
    assert deep.parent.stat().st_mtime < now - 60

    # Do
    result = cleanup.freshness(folder, now)

    # Assert
    assert result is cleanup.Freshness.CHANGED


@pytest.mark.parametrize("how", ["cwd", "worktree"])
def test_a_folder_a_closed_saved_session_points_to_is_kept_claimed(
    tree: Tree, how: str
) -> None:
    """*Prepare*: An old unknown folder; a closed session working inside it,
    by its cwd or by a worktree its metadata lists.
    *Do*: Clean it.
    *Assert*: Kept as claimed; the folder stays.
    """
    # Prepare
    folder = tree.worktrees_root / _BUCKET / "scratch"
    write(folder / "sub" / "f", 10)
    inside = folder / "sub"
    if how == "cwd":
        tree.session("closed", cwd=inside)
    else:
        tree.session("closed", worktrees=[inside])

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/scratch",)))

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/scratch": "claimed"}
    assert folder.is_dir()


def test_a_folder_an_open_session_lists_as_its_worktree_is_kept_in_use(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An old unknown folder an open session lists among its
    worktrees, its cwd elsewhere.
    *Do*: Clean it.
    *Assert*: Kept as in use; the folder stays.
    """
    # Prepare
    folder = tree.worktrees_root / _BUCKET / "scratch"
    write(folder / "sub" / "f", 10)
    tree.session("open", cwd=tree.home / "elsewhere", worktrees=[folder / "sub"])
    monkeypatch.setattr(cleanup.live, "open_sessions", lambda roots: {"open"})

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/scratch",)))

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/scratch": "in_use"}
    assert folder.is_dir()


@pytest.mark.parametrize("how", ["cwd", "worktree"])
def test_a_session_closing_during_the_cleanup_keeps_its_folder(
    tree: Tree, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """*Prepare*: An old unknown folder a session works in, by its cwd or a
    worktree its metadata lists; the session is open when the cleanup starts
    and closes (its lease released) before the folder's move.
    *Do*: Clean the folder.
    *Assert*: The folder stays, kept as in use.
    """
    # Prepare
    folder = tree.worktrees_root / _BUCKET / "scratch"
    write(folder / "sub" / "f", 10)
    inside = folder / "sub"
    if how == "cwd":
        tree.session("closing", cwd=inside)
    else:
        tree.session("closing", cwd=tree.home / "elsewhere", worktrees=[inside])
    probes: list[str] = []

    def open_sessions(_roots: object) -> set[str]:
        # Open at the first probe, the request's start; closed afterwards.
        probes.append("probe")
        return {"closing"} if len(probes) == 1 else set()

    monkeypatch.setattr(cleanup.live, "open_sessions", open_sessions)

    # Do
    response = clean(_request(tree, folders=(f"{_BUCKET}/scratch",)))

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/scratch": "in_use"}
    assert folder.is_dir()


def _trust_store(*trusted: Path) -> object:
    from vibe.core.trusted_folders import TrustedFoldersManager

    return TrustedFoldersManager.from_decisions({
        "trusted": [str(folder.resolve()) for folder in trusted],
        "untrusted": [],
    })


def _git_worktree_add(
    repo: Repo,
    bucket: Path,
    name: str,
    *,
    branch: str | None = None,
    detach: bool = False,
) -> Path:
    bucket.mkdir(parents=True, exist_ok=True)
    target = bucket / name
    if detach:
        repo.git.worktree("add", "--detach", str(target), "HEAD")
    else:
        repo.git.worktree("add", "-b", branch or f"manual/{name}", str(target), "HEAD")
    return target


def test_an_unclaimed_git_worktree_in_a_trusted_repo_is_snapshotted_and_removed_without_deleting_branch(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A real git worktree created via ``git worktree add`` directly
    inside a Vibe bucket (no claim), with a branch, a commit, an uncommitted
    edit, and an untracked file; its main repo is trusted.
    *Do*: Clean it as a worktree with the real grace period after aging it.
    *Assert*: Snapshotted to ``refs/vibe/reaped/<name>-<sha>``, removed from
    disk and ``git worktree list``, trash emptied outside the prune lock, and
    the branch is NOT deleted.
    """
    # Prepare
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    bucket = WORKTREES_DIR.path / _BUCKET
    wt = _git_worktree_add(repo, bucket, "manual-wt", branch="user/feature")
    (wt / "committed.txt").write_text("committed work\n")
    wt_repo = Repo(wt)
    wt_repo.index.add(["committed.txt"])
    wt_repo.index.commit("manual commit")
    (wt / "file.txt").write_text("edited\n")
    (wt / "untracked.txt").write_text("untracked\n")
    admin = Path((wt / ".git").read_text().removeprefix("gitdir:").strip())
    age(wt, 3600)
    age(admin, 3600)
    trust = _trust_store(repo_root)
    item = f"{_BUCKET}/manual-wt"

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(tmp_path / "sessions",),
            worktree_ids=(item,),
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert response.removed == [item]
    assert response.kept == []
    assert not wt.exists()
    assert not admin.exists()
    assert "user/feature" in [head.name for head in repo.heads]
    ref = snapshot_ref(repo, "manual-wt")
    stat_out = repo.git.show("--stat", ref)
    assert "file.txt" in stat_out
    assert "untracked.txt" in stat_out
    assert repo.git.show(f"{ref}:committed.txt") == "committed work"
    assert repo.git.show(f"{ref}:file.txt") == "edited"
    assert repo.git.show(f"{ref}:untracked.txt") == "untracked"


def test_an_unclaimed_detached_head_worktree_is_snapshotted_and_removed(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: An unclaimed detached-HEAD worktree with a local commit.
    *Do*: Clean it with its main repo trusted.
    *Assert*: Removed, and the detached commit stays reachable via the reaped ref.
    """
    # Prepare
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    wt = _git_worktree_add(repo, WORKTREES_DIR.path / _BUCKET, "detached", detach=True)
    (wt / "detached.txt").write_text("only on detached head\n")
    wt_repo = Repo(wt)
    wt_repo.index.add(["detached.txt"])
    wt_repo.index.commit("detached commit")
    trust = _trust_store(repo_root)
    item = f"{_BUCKET}/detached"

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(tmp_path / "sessions",),
            worktree_ids=(item,),
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert response.removed == [item]
    assert not wt.exists()
    ref = snapshot_ref(repo, "detached")
    assert repo.git.show(f"{ref}:detached.txt") == "only on detached head"


def test_an_unclaimed_worktree_of_an_untrusted_repo_is_kept_without_running_git(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: An unclaimed worktree whose main repo is NOT trusted, with
    a marker-writing ``core.fsmonitor`` configured in that repo.
    *Do*: Clean it.
    *Assert*: Kept as ``kept_dirty``, worktree stays, and the untrusted
    repository's git config/fsmonitor was never executed.
    """
    # Prepare
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    wt = _git_worktree_add(repo, WORKTREES_DIR.path / _BUCKET, "untrusted-wt")
    marker = tmp_path / "git-ran-marker"
    repo.config_writer().set_value("core", "fsmonitor", f"touch {marker}").release()
    trust = _trust_store()
    item = f"{_BUCKET}/untrusted-wt"

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(tmp_path / "sessions",),
            worktree_ids=(item,),
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert _reasons(response) == {item: "kept_dirty"}
    assert wt.is_dir()
    assert not marker.exists()


@pytest.mark.parametrize("how", ["cwd", "worktree"])
def test_an_unclaimed_worktree_a_saved_session_points_to_is_kept(
    tree: Tree, tmp_path: Path, how: str
) -> None:
    """*Prepare*: An unclaimed worktree in a trusted repo with a closed saved
    session pointing into it via cwd or meta.json worktrees[].
    *Do*: Clean it.
    *Assert*: Kept as ``claimed``; the worktree stays.
    """
    # Prepare
    wt = tree.worktree("used-wt", claim=False)
    inside = wt / "src"
    if how == "cwd":
        tree.session("closed", cwd=inside)
    else:
        tree.session("closed", worktrees=[inside])
    trust = _trust_store(tree.home / "repo")

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=tree.worktrees_root,
            session_roots=(tree.sessions_root,),
            worktree_ids=(f"{_BUCKET}/used-wt",),
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/used-wt": "claimed"}
    assert wt.is_dir()


def test_an_unclaimed_worktree_an_open_session_points_to_is_kept_in_use(
    tree: Tree, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An unclaimed worktree an open session points into.
    *Do*: Clean it.
    *Assert*: Kept as ``in_use``.
    """
    # Prepare
    wt = tree.worktree("open-wt", claim=False)
    tree.session("open", cwd=wt / "src")
    monkeypatch.setattr(cleanup.live, "open_sessions", lambda roots: {"open"})
    trust = _trust_store(tree.home / "repo")

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=tree.worktrees_root,
            session_roots=(tree.sessions_root,),
            worktree_ids=(f"{_BUCKET}/open-wt",),
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/open-wt": "in_use"}
    assert wt.is_dir()


def test_an_unclaimed_worktree_recently_modified_or_locked_is_kept_in_use(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Three unclaimed worktrees of a trusted repo: one with a deep
    file modified recently, one with its git index touched recently, and one
    locked with ``git worktree lock``.
    *Do*: Clean all three with the real grace period.
    *Assert*: All three kept as ``in_use``.
    """
    # Prepare
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    bucket = WORKTREES_DIR.path / _BUCKET
    deep = _git_worktree_add(repo, bucket, "deep-wt")
    indexed = _git_worktree_add(repo, bucket, "idx-wt")
    locked = _git_worktree_add(repo, bucket, "lock-wt")
    repo.git.worktree("lock", str(locked))
    for wt in (deep, indexed, locked):
        admin = Path((wt / ".git").read_text().removeprefix("gitdir:").strip())
        age(wt, 3600)
        age(admin, 3600)
    (deep / "sub").mkdir()
    (deep / "sub" / "fresh.txt").write_text("active\n")
    idx_admin = Path((indexed / ".git").read_text().removeprefix("gitdir:").strip())
    now = time.time()
    os.utime(idx_admin / "index", (now, now))
    trust = _trust_store(repo_root)
    ids = (f"{_BUCKET}/deep-wt", f"{_BUCKET}/idx-wt", f"{_BUCKET}/lock-wt")

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=ids,
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert _reasons(response) == {item: "in_use" for item in ids}
    assert deep.is_dir() and indexed.is_dir() and locked.is_dir()


def test_an_unclaimed_worktree_walk_reports_progress_and_stops_when_cancelled(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An old unclaimed worktree of a trusted repo with many entries
    and a cancel event set during its freshness walk.
    *Do*: Clean it with the real grace period.
    *Assert*: Progress reports entries checked, cancellation stops before
    snapshotting or removing, and the worktree stays intact.
    """
    # Prepare
    import threading

    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    monkeypatch.setattr(cleanup, "FRESHNESS_CHUNK_ENTRIES", 4)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    wt = _git_worktree_add(repo, WORKTREES_DIR.path / _BUCKET, "huge-wt")
    _cargo_like(wt / "target", 20)
    admin = Path((wt / ".git").read_text().removeprefix("gitdir:").strip())
    age(wt, 3600)
    age(admin, 3600)
    total_entries = sum(1 for _ in wt.rglob("*"))
    trust = _trust_store(repo_root)
    item = f"{_BUCKET}/huge-wt"
    cancel = threading.Event()
    events: list[cleanup.CleanProgressEvent] = []

    def on_progress(event: cleanup.CleanProgressEvent) -> None:
        events.append(event)
        if event.entries_checked > 0:
            cancel.set()

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(item,),
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        ),
        cancel=cancel,
        on_progress=on_progress,
    )

    # Assert
    assert response.cancelled is True
    assert response.removed == []
    assert response.kept == []
    assert wt.is_dir()
    checked = [
        e.entries_checked
        for e in events
        if e.phase == "checking" and e.item_id == item and e.entries_checked > 0
    ]
    assert checked
    assert max(checked) < total_entries
    assert not any(e.phase == "removing" for e in events)


def test_a_spoofed_gitdir_or_standalone_git_dir_is_kept_unsafe(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A trusted repo with a real worktree ``real-wt``, plus in the
    same bucket: ``spoofed`` whose ``.git`` file points to ``real-wt``'s admin
    dir, and ``standalone`` which has a ``.git/`` directory.
    *Do*: Clean ``spoofed`` and ``standalone``.
    *Assert*: Both kept as ``unsafe``; ``real-wt`` and its admin dir are
    untouched.
    """
    # Prepare
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    bucket = WORKTREES_DIR.path / _BUCKET
    real_wt = _git_worktree_add(repo, bucket, "real-wt")
    real_admin = Path((real_wt / ".git").read_text().removeprefix("gitdir:").strip())

    spoofed = bucket / "spoofed"
    spoofed.mkdir(parents=True)
    (spoofed / ".git").write_text(f"gitdir: {real_admin}\n")

    standalone = bucket / "standalone"
    standalone.mkdir(parents=True)
    _init_repo(standalone)

    trust = _trust_store(repo_root, standalone)
    ids = (f"{_BUCKET}/spoofed", f"{_BUCKET}/standalone")

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=ids,
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert _reasons(response) == {
        f"{_BUCKET}/spoofed": "unsafe",
        f"{_BUCKET}/standalone": "unsafe",
    }
    assert real_wt.is_dir()
    assert real_admin.is_dir()
    assert spoofed.is_dir()
    assert standalone.is_dir()


def test_an_unclaimed_worktree_with_a_non_ref_safe_folder_name_is_snapshotted_and_removed(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: An unclaimed linked worktree whose folder name starts with a
    dot and contains a space (invalid in a git ref name verbatim).
    *Do*: Clean it with its main repo trusted.
    *Assert*: Snapshotted under a sanitized ref name and removed cleanly.
    """
    # Prepare
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    wt = _git_worktree_add(
        repo, WORKTREES_DIR.path / _BUCKET, ".my feature", branch="manual/my-feature"
    )
    (wt / "note.txt").write_text("kept\n")
    trust = _trust_store(repo_root)
    item = f"{_BUCKET}/.my feature"

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(item,),
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert response.removed == [item]
    assert not wt.exists()
    ref = snapshot_ref(repo, "my-feature")
    assert repo.git.show(f"{ref}:note.txt") == "kept"


def test_a_session_created_during_worktree_cleanup_keeps_a_queued_folder(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An unmanaged worktree and an unknown folder; while the
    unmanaged worktree is snapshotted, a new closed session pointing into the
    unknown folder is written to disk.
    *Do*: Clean both in one request.
    *Assert*: The worktree is removed and the folder is kept as ``claimed``.
    """
    # Prepare
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    bucket = WORKTREES_DIR.path / _BUCKET
    wt = _git_worktree_add(repo, bucket, "wt-first")
    folder = bucket / "later-folder"
    write(folder / "f", 10)
    sessions_root = tmp_path / "sessions"
    real_snapshot = cleanup.PreparedWorktree.snapshot

    def snapshot_and_spawn_session(
        self: cleanup.PreparedWorktree, *, admin_dir: Path | None = None
    ) -> str:
        ref = real_snapshot(self, admin_dir=admin_dir)
        session_dir = sessions_root / "unified" / "late-session"
        session_dir.mkdir(parents=True)
        (session_dir / "meta.json").write_text(
            json.dumps({"environment": {"working_directory": str(folder)}})
        )
        return ref

    monkeypatch.setattr(
        cleanup.PreparedWorktree, "snapshot", snapshot_and_spawn_session
    )
    trust = _trust_store(repo_root)

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(sessions_root,),
            worktree_ids=(f"{_BUCKET}/wt-first",),
            folder_ids=(f"{_BUCKET}/later-folder",),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert response.removed == [f"{_BUCKET}/wt-first"]
    assert _reasons(response) == {f"{_BUCKET}/later-folder": "claimed"}
    assert not wt.exists()
    assert folder.is_dir()


def test_a_claim_read_error_for_one_worktree_keeps_it_as_error_and_cleans_the_rest(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two worktree ids and an unknown folder; ``WorktreeClaim.read``
    raises unexpectedly on the first worktree id.
    *Do*: Clean them in one request.
    *Assert*: The failing worktree is kept as ``error``; the unknown folder is
    still removed.
    """
    # Prepare
    tree.worktree("boom", claim=False)
    write(tree.worktrees_root / _BUCKET / ".cache" / "lib", 10)
    real_read = cleanup.WorktreeClaim.read

    def flaky_read(self: cleanup.WorktreeClaim) -> object:
        if self.name == "boom":
            raise RuntimeError("disk hiccup")
        return real_read(self)

    monkeypatch.setattr(cleanup.WorktreeClaim, "read", flaky_read)

    # Do
    response = clean(
        _request(tree, worktrees=(f"{_BUCKET}/boom",), folders=(f"{_BUCKET}/.cache",))
    )

    # Assert
    assert _reasons(response) == {f"{_BUCKET}/boom": "error"}
    assert response.removed == [f"{_BUCKET}/.cache"]


def test_a_worktree_with_spoofed_commondir_is_kept_unsafe(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A linked worktree of a trusted repo whose admin ``commondir``
    was rewritten to point to a different, untrusted repository.
    *Do*: Clean it.
    *Assert*: Kept as ``unsafe``; the other repository is untouched and its git
    config never runs.
    """
    # Prepare
    repo_a_root = tmp_path / "repo-a"
    repo_b_root = tmp_path / "repo-b"
    repo_a_root.mkdir()
    repo_b_root.mkdir()
    repo_a = _init_repo(repo_a_root)
    repo_b = _init_repo(repo_b_root)
    marker = tmp_path / "repo-b-ran"
    repo_b.config_writer().set_value("core", "fsmonitor", f"touch {marker}").release()
    wt = _git_worktree_add(repo_a, WORKTREES_DIR.path / _BUCKET, "spoofed-common")
    admin = Path((wt / ".git").read_text().removeprefix("gitdir:").strip())
    (admin / "commondir").write_text(f"{repo_b_root / '.git'}\n")
    trust = _trust_store(repo_a_root)
    item = f"{_BUCKET}/spoofed-common"

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(item,),
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert _reasons(response) == {item: "unsafe"}
    assert wt.is_dir()
    assert not marker.exists()
    assert not [ref for ref in repo_b.refs if ref.path.startswith("refs/vibe/reaped/")]


def test_a_git_file_rewritten_during_freshness_walk_does_not_snapshot_another_repo(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A linked worktree of a trusted repo; while the freshness walk
    runs, its ``.git`` file is rewritten to point at an untrusted repository.
    *Do*: Clean it.
    *Assert*: Kept as ``unsafe``; no git command runs in the untrusted
    repository and no snapshot ref is written there.
    """
    # Prepare
    repo_a_root = tmp_path / "repo-a"
    repo_b_root = tmp_path / "repo-b"
    repo_a_root.mkdir()
    repo_b_root.mkdir()
    repo_a = _init_repo(repo_a_root)
    repo_b = _init_repo(repo_b_root)
    marker = tmp_path / "repo-b-ran"
    repo_b.config_writer().set_value("core", "fsmonitor", f"touch {marker}").release()
    wt = _git_worktree_add(repo_a, WORKTREES_DIR.path / _BUCKET, "racing-wt")
    real_freshness = cleanup.freshness

    def rewrite_during_walk(
        path: Path, now_s: float, **kwargs: object
    ) -> cleanup.Freshness:
        result = real_freshness(path, now_s, **kwargs)  # type: ignore[arg-type]
        (path / ".git").write_text(f"gitdir: {repo_b_root / '.git'}\n")
        return result

    monkeypatch.setattr(cleanup, "freshness", rewrite_during_walk)
    trust = _trust_store(repo_a_root)
    item = f"{_BUCKET}/racing-wt"

    # Do
    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(item,),
            folder_ids=(),
            trust_store=trust,  # type: ignore[arg-type]
        )
    )

    # Assert
    assert _reasons(response) == {item: "unsafe"}
    assert wt.is_dir()
    assert not marker.exists()
    assert not [ref for ref in repo_b.refs if ref.path.startswith("refs/vibe/reaped/")]


def test_a_git_pointer_with_nul_bytes_is_rejected_without_crashing(
    tmp_path: Path, config_dir: Path
) -> None:
    from vibe.app_server._storage_usage.rules import (
        inspect_linked_worktree,
        parse_gitdir_target,
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    bad_git = WORKTREES_DIR.path / _BUCKET / "nul-git"
    bad_git.mkdir(parents=True)
    (bad_git / ".git").write_bytes(b"gitdir: /tmp/bad\x00path\n")

    bad_admin = _git_worktree_add(repo, WORKTREES_DIR.path / _BUCKET, "nul-admin")
    admin_dir = repo_root / ".git" / "worktrees" / "nul-admin"
    (admin_dir / "gitdir").write_bytes(b"/tmp/bad\x00backlink\n")
    (admin_dir / "commondir").write_bytes(b"..\x00/..\n")

    assert parse_gitdir_target(bad_git / ".git") is None
    assert inspect_linked_worktree(bad_git) is None
    assert inspect_linked_worktree(bad_admin) is None

    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(f"{_BUCKET}/nul-git", f"{_BUCKET}/nul-admin"),
            folder_ids=(),
            trust_store=_trust_store(repo_root),  # type: ignore[arg-type]
        )
    )
    assert _reasons(response) == {
        f"{_BUCKET}/nul-git": "unsafe",
        f"{_BUCKET}/nul-admin": "unsafe",
    }


def test_a_failed_admin_dir_removal_logs_a_warning(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    import shutil

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    wt = _git_worktree_add(repo, WORKTREES_DIR.path / _BUCKET, "locked-admin")
    admin_dir = (repo_root / ".git" / "worktrees" / "locked-admin").resolve()
    real_rmtree = shutil.rmtree

    def fail_on_admin(path: Path, *args: object, **kwargs: object) -> None:
        if Path(path).resolve() == admin_dir:
            raise PermissionError("busy admin dir")
        real_rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cleanup.shutil, "rmtree", fail_on_admin)
    item = f"{_BUCKET}/locked-admin"

    with caplog.at_level(logging.WARNING, logger=cleanup.__name__):
        response = clean(
            CleanRequest(
                worktrees_root=WORKTREES_DIR.path,
                session_roots=(),
                worktree_ids=(item,),
                folder_ids=(),
                trust_store=_trust_store(repo_root),  # type: ignore[arg-type]
            )
        )

    assert response.removed == [item]
    assert not wt.exists()
    assert any("admin" in rec.getMessage().lower() for rec in caplog.records)


def test_broken_managed_worktrees_are_removed_by_leftover_cleanup(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: Three non-empty broken managed worktrees matching real
    dogfooding failures: reap_requested with empty session_dirs and missing
    .git; deleted session with dangling gitdir and unremovable mark; archived
    session with corrupt .git file and unremovable mark.
    *Do*: Clean all three via ``storage/leftovers/clean``.
    *Assert*: All three are removed, their claims and unremovable marks are
    gone, and trash is emptied.
    """
    import json
    import shutil

    from vibe.core.git.worktree import BrokenCheckoutError
    from vibe.core.trusted_folders import TrustedFoldersManager

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)
    sessions_root = config_dir / "logs" / "session"
    archived_dir = sessions_root / "unified" / "archived-sess"
    archived_dir.mkdir(parents=True)
    now_iso = datetime.now(UTC).isoformat()
    (archived_dir / "meta.json").write_text(
        json.dumps({
            "session_id": "archived-sess",
            "start_time": now_iso,
            "end_time": now_iso,
            "bumped_at": now_iso,
            "git_commit": None,
            "git_branch": None,
            "username": "tester",
            "archived_at": now_iso,
            "environment": {"working_directory": None},
        })
    )

    with WorktreeRepository.open(repo_root) as repository:
        wt_reap = repository.prepare_auto(suggested_name="reap-req")
        wt_deleted = repository.prepare_auto(suggested_name="deleted-sess")
        wt_archived = repository.prepare_auto(suggested_name="archived-sess-wt")

    m_reap = ManagedWorktree.at(wt_reap.root)
    m_deleted = ManagedWorktree.at(wt_deleted.root)
    m_archived = ManagedWorktree.at(wt_archived.root)
    assert m_reap is not None and m_deleted is not None and m_archived is not None

    rec_reap = m_reap.claim.read()
    assert rec_reap is not None
    m_reap.claim.finish_starting()
    m_reap.claim.write(rec_reap.model_copy(update={"reap_requested": True}))
    (wt_reap.root / ".git").unlink()

    m_deleted.hold("gone", session_dir=sessions_root / "unified" / "gone")
    m_deleted.release_holder("gone")
    admin_deleted = Path(
        (wt_deleted.root / ".git").read_text().strip().removeprefix("gitdir:").strip()
    )
    shutil.rmtree(admin_deleted)
    m_deleted.mark_broken(BrokenCheckoutError("dangling"))

    m_archived.hold("archived-sess", session_dir=archived_dir)
    m_archived.release_holder("archived-sess")
    (wt_archived.root / ".git").write_text("corrupt\n")
    m_archived.mark_broken(BrokenCheckoutError("corrupt"))

    items = tuple(
        f"{m.claim.bucket}/{m.claim.name}" for m in (m_reap, m_deleted, m_archived)
    )
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(sessions_root,),
            worktree_ids=(),
            broken_worktree_ids=items,
            folder_ids=(),
            trust_store=trust_store,
        )
    )

    assert response.removed == list(items)
    assert response.kept == []
    for m in (m_reap, m_deleted, m_archived):
        assert not m.root.exists()
        assert m.claim.read() is None
        assert m.claim.read_unremovable() is None
    trash = WORKTREES_DIR.path / ".trash"
    assert not trash.exists() or not any(trash.iterdir())


def test_broken_worktree_sent_in_worktree_ids_is_not_deleted_without_snapshot(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A managed worktree whose checkout broke after scan time.
    *Do*: Request cleanup via ``worktree_ids`` (the snapshotted path), not
    ``broken_worktree_ids``.
    *Assert*: Kept as ``error``; checkout and user files stay untouched.
    """
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="broke-after-scan")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("gone", session_dir=tmp_path / "sessions" / "gone")
    managed.release_holder("gone")
    (worktree.root / "notes.txt").write_text("unsaved work\n")
    (worktree.root / ".git").unlink()
    item = f"{managed.claim.bucket}/{managed.claim.name}"

    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(item,),
            folder_ids=(),
        )
    )

    assert _reasons(response) == {item: "error"}
    assert (worktree.root / "notes.txt").read_text() == "unsaved work\n"


def test_a_healthy_archived_sessions_worktree_is_still_kept_claimed(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A healthy managed worktree whose claiming session is archived.
    *Do*: Clean it via ``storage/leftovers/clean``.
    *Assert*: Kept as claimed so background reap can snapshot and keep recovery.
    """
    import json

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)
    sessions_root = config_dir / "logs" / "session"
    archived_dir = sessions_root / "unified" / "archived-healthy"
    archived_dir.mkdir(parents=True)
    now_iso = datetime.now(UTC).isoformat()
    (archived_dir / "meta.json").write_text(
        json.dumps({
            "session_id": "archived-healthy",
            "start_time": now_iso,
            "end_time": now_iso,
            "bumped_at": now_iso,
            "git_commit": None,
            "git_branch": None,
            "username": "tester",
            "archived_at": now_iso,
            "environment": {"working_directory": None},
        })
    )
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="healthy-archived")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("archived-healthy", session_dir=archived_dir)
    managed.release_holder("archived-healthy")
    item = f"{managed.claim.bucket}/{managed.claim.name}"

    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(sessions_root,),
            worktree_ids=(),
            broken_worktree_ids=(item,),
            folder_ids=(),
        )
    )

    assert _reasons(response) == {item: "claimed"}
    assert worktree.root.is_dir()


def test_a_broken_worktree_of_an_active_session_is_kept_claimed(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A broken managed worktree whose claiming session is still active.
    *Do*: Clean it via ``storage/leftovers/clean``.
    *Assert*: Kept as claimed; untouched.
    """
    import json

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)
    sessions_root = config_dir / "logs" / "session"
    active_dir = sessions_root / "unified" / "active-sess"
    active_dir.mkdir(parents=True)
    now_iso = datetime.now(UTC).isoformat()
    (active_dir / "meta.json").write_text(
        json.dumps({
            "session_id": "active-sess",
            "start_time": now_iso,
            "end_time": now_iso,
            "bumped_at": now_iso,
            "git_commit": None,
            "git_branch": None,
            "username": "tester",
            "archived_at": None,
            "environment": {"working_directory": None},
        })
    )
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="active-broken")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("active-sess", session_dir=active_dir)
    managed.release_holder("active-sess")
    (worktree.root / ".git").unlink()
    item = f"{managed.claim.bucket}/{managed.claim.name}"

    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(sessions_root,),
            worktree_ids=(),
            broken_worktree_ids=(item,),
            folder_ids=(),
        )
    )

    assert _reasons(response) == {item: "claimed"}
    assert worktree.root.is_dir()


def test_a_broken_held_worktree_is_kept_in_use(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A broken managed worktree with a live holder.
    *Do*: Clean it via ``storage/leftovers/clean``.
    *Assert*: Kept as in_use; untouched.
    """
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="held-broken")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("live", session_dir=tmp_path / "sessions" / "gone")
    (worktree.root / ".git").unlink()
    item = f"{managed.claim.bucket}/{managed.claim.name}"

    try:
        response = clean(
            CleanRequest(
                worktrees_root=WORKTREES_DIR.path,
                session_roots=(),
                worktree_ids=(),
                broken_worktree_ids=(item,),
                folder_ids=(),
            )
        )
    finally:
        managed.release_holder("live")

    assert _reasons(response) == {item: "in_use"}
    assert worktree.root.is_dir()


def test_a_broken_worktree_is_deleted_only_once_the_prune_lock_is_released(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A non-empty broken managed worktree; watch the prune lock and
    trash deletion.
    *Do*: Clean it via ``storage/leftovers/clean``.
    *Assert*: Moving to trash happens under the prune lock; deleting from trash
    runs only after the lock is released.
    """
    from vibe.core.git.worktree import repository as wt_repo

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="lock-order")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("gone", session_dir=tmp_path / "sessions" / "gone")
    managed.release_holder("gone")
    (worktree.root / ".git").unlink()
    item = f"{managed.claim.bucket}/{managed.claim.name}"

    held = False
    real_lock = wt_repo.worktree_prune_lock

    @contextmanager
    def watched_lock() -> Iterator[None]:
        nonlocal held
        with real_lock():
            held = True
            try:
                yield
            finally:
                held = False

    deletes: list[bool] = []
    real_empty = cleanup.ManagedWorktree.empty_trash

    def watched_empty() -> None:
        deletes.append(held)
        real_empty()

    monkeypatch.setattr(wt_repo, "worktree_prune_lock", watched_lock)
    monkeypatch.setattr(cleanup.ManagedWorktree, "empty_trash", watched_empty)

    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(),
            broken_worktree_ids=(item,),
            folder_ids=(),
        )
    )

    assert response.removed == [item]
    assert deletes == [False]
    trash = WORKTREES_DIR.path / ".trash"
    assert not trash.exists() or not any(trash.iterdir())


def test_an_active_session_joining_before_broken_removal_reports_claimed(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A broken managed worktree with no existing sessions when
    ``remove_broken_worktree`` starts; an active session joins the claim
    before ``remove_broken`` runs.
    *Do*: Clean it via ``storage/leftovers/clean``.
    *Assert*: Kept as ``claimed`` (not ``error``); directory untouched.
    """
    import json

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)
    sessions_root = config_dir / "logs" / "session"
    active_dir = sessions_root / "unified" / "late-joiner"
    active_dir.mkdir(parents=True)
    now_iso = datetime.now(UTC).isoformat()
    (active_dir / "meta.json").write_text(
        json.dumps({
            "session_id": "late-joiner",
            "start_time": now_iso,
            "end_time": now_iso,
            "bumped_at": now_iso,
            "git_commit": None,
            "git_branch": None,
            "username": "tester",
            "archived_at": None,
            "environment": {"working_directory": None},
        })
    )
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="late-join")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("gone", session_dir=sessions_root / "unified" / "gone")
    managed.release_holder("gone")
    (worktree.root / ".git").unlink()
    item = f"{managed.claim.bucket}/{managed.claim.name}"

    real_remove_broken = ManagedWorktree.remove_broken

    def join_then_remove_broken(
        self: ManagedWorktree, **kwargs: object
    ) -> WorktreeRelease:
        self.hold("late-joiner", session_dir=active_dir)
        self.release_holder("late-joiner")
        return real_remove_broken(self, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ManagedWorktree, "remove_broken", join_then_remove_broken)

    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(sessions_root,),
            worktree_ids=(),
            broken_worktree_ids=(item,),
            folder_ids=(),
        )
    )

    assert _reasons(response) == {item: "claimed"}
    assert worktree.root.is_dir()


def test_stale_broken_mark_on_recovered_worktree_falls_back_to_snapshotted_release(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A managed worktree with deleted session and a stale
    ``unremovable.json`` mark whose checkout is now healthy again (e.g. after a
    transient error).
    *Do*: Clean it via ``broken_worktree_ids``.
    *Assert*: Snapshots dirty work and removes it cleanly instead of stranding
    it with ``error``.
    """
    from vibe.core.git.worktree import BrokenCheckoutError
    from vibe.core.trusted_folders import TrustedFoldersManager

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _init_repo(repo_root)
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="recovered-stale-mark")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("gone", session_dir=tmp_path / "sessions" / "gone")
    managed.release_holder("gone")
    (worktree.root / "saved.txt").write_text("must be snapshotted\n")
    managed.mark_broken(BrokenCheckoutError("transient"))
    assert managed.marked_broken() is True
    item = f"{managed.claim.bucket}/{managed.claim.name}"
    trust_store = TrustedFoldersManager.from_decisions({
        "trusted": [str(repo_root)],
        "untrusted": [],
    })

    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(),
            worktree_ids=(),
            broken_worktree_ids=(item,),
            folder_ids=(),
            trust_store=trust_store,
        )
    )

    assert response.removed == [item]
    assert response.kept == []
    assert not worktree.root.exists()
    refs = [ref.path for ref in repo.refs if "reaped/recovered-stale-mark" in ref.path]
    assert refs
    saved = repo.commit(refs[0])
    assert saved.tree["saved.txt"].data_stream.read() == b"must be snapshotted\n"


def test_stale_broken_mark_on_recovered_archived_worktree_clears_mark_and_keeps_claimed(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A healthy archived-session worktree with a stale
    ``unremovable.json`` mark.
    *Do*: Clean it via ``broken_worktree_ids``.
    *Assert*: Kept as ``claimed`` (for background reap to snapshot) and the
    stale ``unremovable.json`` mark is cleared.
    """
    import json

    from vibe.core.git.worktree import BrokenCheckoutError

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)
    sessions_root = config_dir / "logs" / "session"
    archived_dir = sessions_root / "unified" / "archived-recovered"
    archived_dir.mkdir(parents=True)
    now_iso = datetime.now(UTC).isoformat()
    (archived_dir / "meta.json").write_text(
        json.dumps({
            "session_id": "archived-recovered",
            "start_time": now_iso,
            "end_time": now_iso,
            "bumped_at": now_iso,
            "git_commit": None,
            "git_branch": None,
            "username": "tester",
            "archived_at": now_iso,
            "environment": {"working_directory": None},
        })
    )
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name="archived-recovered-wt")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("archived-recovered", session_dir=archived_dir)
    managed.release_holder("archived-recovered")
    managed.mark_broken(BrokenCheckoutError("transient"))
    assert managed.marked_broken() is True
    item = f"{managed.claim.bucket}/{managed.claim.name}"

    response = clean(
        CleanRequest(
            worktrees_root=WORKTREES_DIR.path,
            session_roots=(sessions_root,),
            worktree_ids=(),
            broken_worktree_ids=(item,),
            folder_ids=(),
        )
    )

    assert _reasons(response) == {item: "claimed"}
    assert worktree.root.is_dir()
    assert managed.claim.read_unremovable() is None


def _age_tree(root: Path, seconds: float) -> None:
    when = time.time() - seconds
    for folder, dirs, names in os.walk(root, topdown=False):
        for name in [*dirs, *names]:
            os.utime(os.path.join(folder, name), (when, when))
    os.utime(root, (when, when))


def test_freshness_chunk_walks_across_multiple_chunks_and_detects_change(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An old folder with several subdirectories and files.
    *Do*: Drive ``cleanup.freshness`` via ``cleanup.freshness_chunk`` with a
    tiny chunk budget; then touch a deep file and repeat.
    *Assert*: The first walk spans multiple chunks via an opaque ``walkId``
    without shipping the DFS stack, reports progress before returning
    ``UNCHANGED``, releases its handle on completion, and after touching the
    file returns ``CHANGED`` and releases its handle.
    """
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    folder = tree.worktrees_root / "repo-0123456789ab" / ".chunked"
    for idx in range(6):
        write(folder / f"sub{idx}" / "a.txt", 10)
        write(folder / f"sub{idx}" / "b.txt", 10)
    _age_tree(folder, 3600)

    chunks_run = 0
    seen_requests: list[dict[str, Any]] = []
    seen_responses: list[dict[str, Any]] = []
    progress: list[int] = []

    def small_chunk_runner(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal chunks_run
        seen_requests.append(dict(args))
        if args.get("action") != "close":
            chunks_run += 1
        res = cleanup.freshness_chunk({**args, "maxEntries": 4})
        seen_responses.append(dict(res))
        return res

    result = cleanup.freshness(
        folder,
        time.time(),
        chunk_runner=small_chunk_runner,
        on_progress=progress.append,
        recheck_after_s=9999.0,
    )

    assert result is cleanup.Freshness.UNCHANGED
    assert chunks_run >= 3
    assert len(progress) >= 3
    assert progress == sorted(progress)
    assert seen_requests[0]["action"] == "start"
    assert all(req["action"] == "next" for req in seen_requests[1:])
    assert all(
        "stack" not in req and "pending" not in req and "path" not in req
        for req in seen_requests[1:]
    )
    assert all(set(res) <= {"status", "entries", "walkId"} for res in seen_responses)
    assert not cleanup._WALK_STATES
    assert not cleanup._WALK_ACTIVE

    (folder / "sub0" / "fresh.txt").write_bytes(b"fresh")
    changed = cleanup.freshness(
        folder, time.time(), chunk_runner=small_chunk_runner, recheck_after_s=9999.0
    )
    assert changed is cleanup.Freshness.CHANGED
    assert not cleanup._WALK_STATES
    assert not cleanup._WALK_ACTIVE


def test_write_in_already_visited_subfolder_during_slow_walk_is_caught_by_rewalk(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An old unknown folder with two subdirectories; after the
    first subdirectory is visited during the first walk, a write lands inside
    that already-visited subdirectory. ``FRESHNESS_RECHECK_AFTER_S`` is 0 so
    the warm-cache verification pass runs before moving the folder.
    *Do*: Clean the folder via ``cleanup.clean``.
    *Assert*: The second pass catches the write in the already-visited
    subdirectory and keeps the folder as ``in_use``.
    """
    folder = tree.worktrees_root / "repo-0123456789ab" / ".build-cache"
    sub_a = folder / "a"
    sub_b = folder / "b"
    write(sub_a / "old_a.o", 10)
    write(sub_b / "old_b.o", 10)
    _age_tree(folder, 3600)

    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    monkeypatch.setattr(cleanup, "FRESHNESS_RECHECK_AFTER_S", 0.0)
    wrote_in_visited = False
    visited_subdir: Path | None = None

    def chunk_with_midwalk_write(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal wrote_in_visited, visited_subdir
        before_stack: set[str] = set()
        walk_id = args.get("walkId")
        if isinstance(walk_id, str) and walk_id in cleanup._WALK_STATES:
            before_stack = set(cleanup._WALK_STATES[walk_id].stack)
        result = cleanup.freshness_chunk({**args, "maxEntries": 1})
        if args.get("action") == "next" and not wrote_in_visited:
            after_id = result.get("walkId")
            remaining = (
                set(cleanup._WALK_STATES[after_id].stack)
                if isinstance(after_id, str) and after_id in cleanup._WALK_STATES
                else set()
            )
            # Identify whichever of sub_a / sub_b was already popped and visited.
            for candidate in (sub_a, sub_b):
                if (
                    os.fspath(candidate) not in remaining
                    and os.fspath(candidate) in before_stack
                ):
                    visited_subdir = candidate
                    (candidate / "build_output.o").write_bytes(b"fresh")
                    wrote_in_visited = True
                    break
        return result

    response = clean(
        CleanRequest(
            worktrees_root=tree.worktrees_root,
            session_roots=(tree.sessions_root,),
            worktree_ids=(),
            folder_ids=("repo-0123456789ab/.build-cache",),
        ),
        chunk_runner=chunk_with_midwalk_write,
    )

    assert wrote_in_visited is True
    assert visited_subdir is not None
    assert response.removed == []
    assert _reasons(response) == {"repo-0123456789ab/.build-cache": "in_use"}
    assert folder.is_dir()
    assert not cleanup._WALK_STATES


def test_malformed_more_chunk_without_walk_id_fails_closed(tree: Tree) -> None:
    """*Prepare*: An old unknown folder and chunk runners returning
    ``status: "more"`` with a missing or empty ``walkId``, or malformed
    requests passed directly to ``freshness_chunk``.
    *Do*: Check freshness with each chunk runner and call ``freshness_chunk``
    with invalid/unknown inputs.
    *Assert*: Every malformed or unrecognized handle fails closed as
    ``Freshness.CHANGED`` / ``"changed"``, and any prior handle is still closed.
    """
    folder = tree.worktrees_root / "repo-0123456789ab" / ".old"
    write(folder / "a.txt", 10)
    _age_tree(folder, 3600)

    def missing_walk_id(_args: dict[str, Any]) -> dict[str, Any]:
        return {"status": "more", "entries": 5}

    def empty_walk_id(_args: dict[str, Any]) -> dict[str, Any]:
        return {"status": "more", "entries": 5, "walkId": ""}

    closed_ids: list[str] = []
    calls = 0

    def bad_second_chunk(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal calls
        if args.get("action") == "close":
            closed_ids.append(str(args["walkId"]))
            return {"status": "closed"}
        calls += 1
        if calls == 1:
            return {"status": "more", "entries": 2, "walkId": "w-first"}
        return {"status": "more", "entries": 2, "walkId": ""}

    assert (
        cleanup.freshness(folder, time.time(), chunk_runner=missing_walk_id)
        is cleanup.Freshness.CHANGED
    )
    assert (
        cleanup.freshness(folder, time.time(), chunk_runner=empty_walk_id)
        is cleanup.Freshness.CHANGED
    )
    assert (
        cleanup.freshness(folder, time.time(), chunk_runner=bad_second_chunk)
        is cleanup.Freshness.CHANGED
    )
    assert closed_ids == ["w-first"]
    assert (
        cleanup.freshness_chunk({"action": "next", "walkId": "does-not-exist"})[
            "status"
        ]
        == "changed"
    )
    assert cleanup.freshness_chunk({"action": "next", "walkId": ""})["status"] == (
        "changed"
    )
    assert cleanup.freshness_chunk({"action": "unknown"})["status"] == "changed"
    assert cleanup.freshness_chunk({"action": "start", "path": ""})["status"] == (
        "changed"
    )
    for bad_cutoff in (float("nan"), float("inf"), float("-inf")):
        assert (
            cleanup.freshness_chunk({
                "action": "start",
                "path": os.fspath(folder),
                "cutoff": bad_cutoff,
            })["status"]
            == "changed"
        )
    assert (
        cleanup.freshness_chunk({
            "action": "start",
            "path": os.fspath(folder),
            "cutoff": time.time() - 600,
            "maxSeconds": float("nan"),
        })["status"]
        == "changed"
    )
    assert not cleanup._WALK_STATES


def test_freshness_chunk_bounded_lru_evicts_oldest_walk_and_fails_closed(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: ``FRESHNESS_MAX_WALKS = 2`` and three old folders each
    requiring multiple chunks.
    *Do*: Start walks 0 and 1, advance walk 0 by one ``"next"`` chunk so walk 0
    is promoted as most-recently-used and walk 1 becomes least-recently-used,
    then start walk 2 so walk 1 is evicted.
    *Assert*: The walk table never exceeds capacity, advancing evicted walk 1
    fails closed as ``"changed"``, and walks 0 and 2 still complete as
    ``"unchanged"`` leaving the table empty.
    """
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    monkeypatch.setattr(cleanup, "FRESHNESS_MAX_WALKS", 2)
    cutoff = time.time() - 600
    folders = []
    for idx in range(3):
        folder = tree.worktrees_root / "repo-0123456789ab" / f".lru-{idx}"
        for file_idx in range(8):
            write(folder / f"f{file_idx}.txt", 10)
        _age_tree(folder, 3600)
        folders.append(folder)

    walk_ids: list[str] = []
    for folder in folders[:2]:
        res = cleanup.freshness_chunk({
            "action": "start",
            "path": os.fspath(folder),
            "cutoff": cutoff,
            "maxEntries": 2,
        })
        assert res["status"] == "more"
        walk_ids.append(str(res["walkId"]))
        assert len(cleanup._WALK_STATES) <= 2

    # Advance walk 0 to promote its recency ahead of walk 1 (true LRU vs FIFO).
    promoted = cleanup.freshness_chunk({
        "action": "next",
        "walkId": walk_ids[0],
        "maxEntries": 2,
    })
    assert promoted["status"] == "more"

    res2 = cleanup.freshness_chunk({
        "action": "start",
        "path": os.fspath(folders[2]),
        "cutoff": cutoff,
        "maxEntries": 2,
    })
    assert res2["status"] == "more"
    walk_ids.append(str(res2["walkId"]))
    assert len(cleanup._WALK_STATES) == 2

    # Walk 1 (least recently used) was evicted by walk 2 -> fails closed.
    assert walk_ids[1] not in cleanup._WALK_STATES
    assert (
        cleanup.freshness_chunk({"action": "next", "walkId": walk_ids[1]})["status"]
        == "changed"
    )

    # Walks 0 and 2 remain live and complete cleanly.
    for walk_id in (walk_ids[0], walk_ids[2]):
        while True:
            res = cleanup.freshness_chunk({
                "action": "next",
                "walkId": walk_id,
                "maxEntries": 2,
            })
            if res["status"] != "more":
                assert res["status"] == "unchanged"
                break
    assert not cleanup._WALK_STATES
    assert not cleanup._WALK_ACTIVE


def test_freshness_walk_releases_handle_on_error_and_concurrent_close(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An old folder needing multiple chunks.
    *Do*: (1) Raise inside ``on_progress`` after chunk 1; (2) raise inside
    ``_advance_walk`` during ``next``; (3) call ``close`` while a walk is
    checked out in ``_WALK_ACTIVE``.
    *Assert*: In every case the walk handle is removed and neither
    ``_WALK_STATES`` nor ``_WALK_ACTIVE`` retains state.
    """
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    folder = tree.worktrees_root / "repo-0123456789ab" / ".err-cleanup"
    for i in range(10):
        write(folder / f"sub{i}" / "a.txt", 10)
    _age_tree(folder, 3600)

    # 1. Exception in on_progress triggers finally -> closes handle.
    def boom(_entries: int) -> None:
        raise RuntimeError("progress boom")

    with pytest.raises(RuntimeError, match="progress boom"):
        cleanup.freshness(
            folder,
            time.time(),
            on_progress=boom,
            chunk_runner=lambda args: cleanup.freshness_chunk({
                **args,
                "maxEntries": 2,
            }),
            recheck_after_s=9999.0,
        )
    assert not cleanup._WALK_STATES
    assert not cleanup._WALK_ACTIVE

    # 2. Exception inside _advance_walk during "next" drops handle.
    cutoff = time.time() - 600
    started = cleanup.freshness_chunk({
        "action": "start",
        "path": os.fspath(folder),
        "cutoff": cutoff,
        "maxEntries": 2,
    })
    assert started["status"] == "more"
    walk_id = str(started["walkId"])

    def failing_advance(*_a: Any, **_kw: Any) -> tuple[str, int]:
        raise RuntimeError("worker boom")

    with monkeypatch.context() as mp:
        mp.setattr(cleanup, "_advance_walk", failing_advance)
        with pytest.raises(RuntimeError, match="worker boom"):
            cleanup.freshness_chunk({"action": "next", "walkId": walk_id})
    assert not cleanup._WALK_STATES
    assert not cleanup._WALK_ACTIVE

    # 3. Concurrent close while "next" is executing drops handle and fails closed.
    started2 = cleanup.freshness_chunk({
        "action": "start",
        "path": os.fspath(folder),
        "cutoff": cutoff,
        "maxEntries": 2,
    })
    assert started2["status"] == "more"
    walk_id2 = str(started2["walkId"])
    real_advance = cleanup._advance_walk

    def advance_with_concurrent_close(
        state: cleanup._WalkState, max_entries: int, deadline: float
    ) -> tuple[str, int]:
        cleanup.freshness_chunk({"action": "close", "walkId": walk_id2})
        return real_advance(state, max_entries, deadline)

    with monkeypatch.context() as mp:
        mp.setattr(cleanup, "_advance_walk", advance_with_concurrent_close)
        res = cleanup.freshness_chunk({
            "action": "next",
            "walkId": walk_id2,
            "maxEntries": 2,
        })
    assert res["status"] == "changed"
    assert not cleanup._WALK_STATES
    assert not cleanup._WALK_ACTIVE


def test_freshness_chunk_bounds_a_single_large_directory_and_resumes(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: One flat directory with 25 old files and a nested
    subdirectory, walked with ``maxEntries=5`` and with ``maxSeconds=0.0``.
    *Do*: Run ``cleanup.freshness`` on the old folder (checking entry counts,
    no double-counting, and cached ``os.listdir``), with ``maxSeconds=0.0``,
    with cancellation after two chunks, after touching files in the nested
    subdir or tail slice, and after creating an early-sorting file between
    chunks.
    *Assert*: Every chunk stays within its bound, ``os.listdir`` runs once
    per pending directory, walk handles are released on completion and
    cancellation, cancellation stops promptly, and every write returns
    ``CHANGED``.
    """
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    folder = tree.worktrees_root / "repo-0123456789ab" / ".flat"
    for i in range(25):
        write(folder / f"f{i:02d}.txt", 10)
    nested = folder / "m_nested"
    write(nested / "deep.txt", 10)
    _age_tree(folder, 3600)

    chunk_sizes: list[int] = []
    listdir_calls = 0
    real_listdir = os.listdir

    def counting_listdir(target: str) -> list[str]:
        nonlocal listdir_calls
        listdir_calls += 1
        return real_listdir(target)

    monkeypatch.setattr(cleanup.os, "listdir", counting_listdir)

    def bounded_runner(args: dict[str, Any]) -> dict[str, Any]:
        res = cleanup.freshness_chunk({**args, "maxEntries": 5})
        if args.get("action") != "close":
            chunk_sizes.append(int(res["entries"]))
        return res

    verdict = cleanup.freshness(
        folder, time.time(), chunk_runner=bounded_runner, recheck_after_s=9999.0
    )
    assert verdict is cleanup.Freshness.UNCHANGED
    assert len(chunk_sizes) >= 6
    assert max(chunk_sizes) <= 5
    # 25 files + 1 nested dir + 1 deep file = 27 exact entries (no double-counting).
    assert sum(chunk_sizes) == 27
    # Sorted directory listing cached on the walk handle and freed on completion.
    assert listdir_calls == 1
    assert not cleanup._WALK_STATES

    # maxSeconds=0.0 bounds a large flat dir even when maxEntries is huge.
    timed_chunks = 0

    def time_bounded_runner(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal timed_chunks
        if args.get("action") != "close":
            timed_chunks += 1
        return cleanup.freshness_chunk({
            **args,
            "maxEntries": 10_000,
            "maxSeconds": 0.0,
        })

    assert (
        cleanup.freshness(
            folder,
            time.time(),
            chunk_runner=time_bounded_runner,
            recheck_after_s=9999.0,
        )
        is cleanup.Freshness.UNCHANGED
    )
    assert timed_chunks >= 25
    assert not cleanup._WALK_STATES

    # Cancellation stops between mid-directory chunks and closes the handle.
    import threading

    cancel = threading.Event()
    cancelled_chunks = 0
    close_calls = 0

    def cancelling_runner(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal cancelled_chunks, close_calls
        if args.get("action") == "close":
            close_calls += 1
        else:
            cancelled_chunks += 1
        res = cleanup.freshness_chunk({**args, "maxEntries": 5})
        if cancelled_chunks >= 2:
            cancel.set()
        return res

    cancelled = cleanup.freshness(
        folder,
        time.time(),
        cancel=cancel,
        chunk_runner=cancelling_runner,
        recheck_after_s=9999.0,
    )
    assert cancelled is cleanup.Freshness.CANCELLED
    assert cancelled_chunks == 2
    assert close_calls == 1
    assert not cleanup._WALK_STATES

    # Fresh write inside the nested subdir discovered during sorted slices is caught.
    (nested / "deep.txt").write_bytes(b"fresh")
    assert (
        cleanup.freshness(
            folder, time.time(), chunk_runner=bounded_runner, recheck_after_s=9999.0
        )
        is cleanup.Freshness.CHANGED
    )
    assert not cleanup._WALK_STATES
    _age_tree(folder, 3600)

    # Fresh write in the last sorted slice of the flat directory is caught.
    (folder / "f24.txt").write_bytes(b"fresh")
    assert (
        cleanup.freshness(
            folder, time.time(), chunk_runner=bounded_runner, recheck_after_s=9999.0
        )
        is cleanup.Freshness.CHANGED
    )
    assert not cleanup._WALK_STATES
    _age_tree(folder, 3600)

    # Creating a file whose name sorts before the cursor between chunks is caught
    # via the directory's own mtime check on resume.
    created_between = False

    def create_mid_dir_runner(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal created_between
        res = cleanup.freshness_chunk({**args, "maxEntries": 5})
        walk_id = res.get("walkId")
        if (
            not created_between
            and isinstance(walk_id, str)
            and walk_id in cleanup._WALK_STATES
            and cleanup._WALK_STATES[walk_id].pending is not None
        ):
            (folder / "a_new_early_file.txt").write_bytes(b"fresh")
            created_between = True
        return res

    assert (
        cleanup.freshness(
            folder,
            time.time(),
            chunk_runner=create_mid_dir_runner,
            recheck_after_s=9999.0,
        )
        is cleanup.Freshness.CHANGED
    )
    assert created_between is True
    assert not cleanup._WALK_STATES


def test_freshness_chunk_bounds_empty_subdirs(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A folder containing many empty subdirectories (which add 0
    entries when scanned).
    *Do*: Walk with ``maxEntries=4``.
    *Assert*: Empty subdirectories still yield between chunks via
    ``dirs_visited`` and the walk returns ``UNCHANGED`` with exact entry count.
    """
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    folder = tree.worktrees_root / "repo-0123456789ab" / ".empties"
    for i in range(12):
        (folder / f"empty_{i:02d}").mkdir(parents=True)
    _age_tree(folder, 3600)

    chunks = 0
    total_entries = 0

    def runner(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal chunks, total_entries
        chunks += 1
        res = cleanup.freshness_chunk({**args, "maxEntries": 4})
        total_entries += int(res["entries"])
        return res

    verdict = cleanup.freshness(
        folder, time.time(), chunk_runner=runner, recheck_after_s=9999.0
    )
    assert verdict is cleanup.Freshness.UNCHANGED
    # 12 top-level entries (pending) + 12 empty dirs (>= 3 pops at maxEntries=4).
    assert chunks >= 6
    assert total_entries == 12
    assert not cleanup._WALK_STATES


def test_freshness_chunk_repushes_overflowing_dir_mid_chunk_without_double_counting(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A folder with two subdirs (``small`` with 2 files, ``big``
    with 6 files) so regardless of ``os.scandir`` order, ``big`` is entered
    mid-chunk with ``entries_before > 0`` at ``maxEntries=5``.
    *Do*: Walk with ``maxEntries=5``.
    *Assert*: The mid-chunk re-push branch fires (``pending is None`` with
    ``big`` back on ``stack``), ``big`` then completes via bounded pending
    slices, and total reported entries equals the exact count (10) with no
    double-counting.
    """
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    folder = tree.worktrees_root / "repo-0123456789ab" / ".repush"
    small = folder / "small"
    for i in range(2):
        write(small / f"s{i}.txt", 10)
    big = folder / "big"
    for i in range(6):
        write(big / f"b{i}.txt", 10)
    _age_tree(folder, 3600)

    repushed_big = False
    used_pending_big = False
    total_entries = 0

    def runner(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal repushed_big, used_pending_big, total_entries
        res = cleanup.freshness_chunk({**args, "maxEntries": 5, "maxSeconds": 60.0})
        total_entries += int(res["entries"])
        walk_id = res.get("walkId")
        state = cleanup._WALK_STATES.get(walk_id) if isinstance(walk_id, str) else None
        if (
            res["status"] == "more"
            and state is not None
            and state.pending is None
            and str(big) in state.stack
            and int(res["entries"]) in (2, 4)
        ):
            repushed_big = True
        if (
            res["status"] == "more"
            and state is not None
            and state.pending is not None
            and state.pending.directory == str(big)
        ):
            used_pending_big = True
        return res

    verdict = cleanup.freshness(
        folder, time.time(), chunk_runner=runner, recheck_after_s=9999.0
    )
    assert verdict is cleanup.Freshness.UNCHANGED
    assert repushed_big is True
    assert used_pending_big is True
    # Exact entry count: 2 top-level subdirs + 2 in small + 6 in big = 10.
    assert total_entries == 10
    assert not cleanup._WALK_STATES
