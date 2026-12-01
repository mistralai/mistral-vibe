from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event

from git import Repo
import pytest

from tests.stubs.background_worker import in_process_worktree_housekeeping
from tests.stubs.worktree_snapshots import snapshot_ref
from vibe.app_server._worktree_cleanup import WorktreeCleanup
from vibe.app_server._worktree_session import SessionWorktrees
from vibe.core.git.worktree import ManagedWorktree, PreparedWorktree, WorktreeRepository
from vibe.core.git.worktree.record import WorktreeClaim
from vibe.core.trusted_folders import TrustedFoldersManager


def _init_repo(root: Path) -> Repo:
    repo = Repo.init(root, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (root / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    return repo


def _managed_worktree(
    root: Path, name: str
) -> tuple[PreparedWorktree, ManagedWorktree]:
    """A worktree one session worked in, then closed."""
    with WorktreeRepository.open(root) as repository:
        worktree = repository.prepare_auto(suggested_name=name)
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold(name, session_dir=root / "sessions" / name)
    managed.release_holder(name)
    return worktree, managed


@contextmanager
def _paused_snapshot(monkeypatch: pytest.MonkeyPatch) -> Iterator[Event]:
    snapshot = PreparedWorktree.snapshot
    started = Event()
    release = Event()

    def paused(prepared: PreparedWorktree) -> str:
        started.set()
        release.wait(timeout=30)
        return snapshot(prepared)

    monkeypatch.setattr(PreparedWorktree, "snapshot", paused)
    try:
        yield started
    finally:
        release.set()


type SessionFinished = Callable[[Path], bool]


def _archived(_session_dir: Path) -> bool:
    return True


@pytest.fixture
def cleanup() -> Iterator[WorktreeCleanup]:
    service = WorktreeCleanup(session_finished=_archived, retry_delays=(0.01,))
    yield service
    assert service.wait_idle(timeout=30)


def test_an_archived_sessions_worktree_is_removed_in_the_background(
    tmp_path: Path, cleanup: WorktreeCleanup
) -> None:
    """*Prepare*: A worktree whose only session is archived, which nobody holds.
    *Do*: Schedule its cleanup.
    *Assert*: It is snapshotted and removed without the caller doing it.
    """
    # Prepare
    repo = _init_repo(tmp_path)
    worktree, _ = _managed_worktree(tmp_path, "archived")

    # Do
    cleanup.schedule(worktree.root)

    # Assert
    assert cleanup.wait_idle(timeout=30)
    assert not worktree.root.exists()
    assert repo.commit(snapshot_ref(repo, worktree.name))


def test_scheduling_does_not_wait_for_the_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup: WorktreeCleanup
) -> None:
    _init_repo(tmp_path)
    worktree, _ = _managed_worktree(tmp_path, "slow")

    with _paused_snapshot(monkeypatch) as snapshot_started:
        cleanup.schedule(worktree.root)

        assert snapshot_started.wait(timeout=10)
        assert worktree.root.is_dir()


def test_a_held_worktree_is_removed_once_its_last_session_releases_it(
    tmp_path: Path, cleanup: WorktreeCleanup
) -> None:
    """*Prepare*: An archived session's worktree another session still holds.
    *Do*: Schedule cleanup, then release the final holder and schedule again.
    *Assert*: It survives while held and goes after the release.
    """
    # Prepare
    _init_repo(tmp_path)
    worktree, managed = _managed_worktree(tmp_path, "shared")
    managed.hold("session-b")

    # Do
    cleanup.schedule(worktree.root)
    assert cleanup.wait_idle(timeout=30)
    still_there = worktree.root.is_dir()
    managed.release_holder("session-b")
    cleanup.schedule(worktree.root)

    # Assert
    assert cleanup.wait_idle(timeout=30)
    assert still_there
    assert not worktree.root.exists()


def test_a_worktree_whose_session_is_not_archived_is_kept(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    worktree, _ = _managed_worktree(tmp_path, "active")
    service = WorktreeCleanup(session_finished=lambda _dir: False)

    service.schedule(worktree.root)

    assert service.wait_idle(timeout=30)
    assert worktree.root.is_dir()


def test_a_startup_sweep_removes_what_an_earlier_process_left(
    tmp_path: Path, cleanup: WorktreeCleanup
) -> None:
    """*Prepare*: An archived session's worktree and a moved-aside worktree
    that the process removing them died before deleting.
    *Do*: Sweep at startup.
    *Assert*: Both are gone.
    """
    # Prepare
    _init_repo(tmp_path)
    worktree, _ = _managed_worktree(tmp_path, "left-behind")
    leftover = WorktreeClaim.trash_root() / "interrupted"
    (leftover / "nested").mkdir(parents=True)
    (leftover / "nested" / "file.txt").write_text("partly deleted\n")

    # Do
    cleanup.sweep()

    # Assert
    assert cleanup.wait_idle(timeout=30)
    assert not worktree.root.exists()
    assert not leftover.exists()


def test_a_startup_sweep_honours_a_removal_an_older_version_requested(
    tmp_path: Path,
) -> None:
    """An upgrade must not strand a removal the older Desktop had pending."""
    _init_repo(tmp_path)
    with WorktreeRepository.open(tmp_path) as repository:
        worktree = repository.prepare_auto(suggested_name="before-upgrade")
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    managed.hold("older-session")
    managed.release_holder("older-session")
    record = managed.claim.read()
    assert record is not None
    managed.claim.write(record.model_copy(update={"reap_requested": True}))
    service = WorktreeCleanup(session_finished=lambda _dir: False)

    service.sweep()

    assert service.wait_idle(timeout=30)
    assert not worktree.root.exists()


def test_a_failed_reap_does_not_stop_later_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup: WorktreeCleanup
) -> None:
    # Prepare
    _init_repo(tmp_path)
    failing, failing_managed = _managed_worktree(tmp_path, "failing")
    other, _ = _managed_worktree(tmp_path, "other")
    reap_if_finished = ManagedWorktree.reap_if_finished

    def fail_first(
        managed: ManagedWorktree,
        finished: SessionFinished,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> object:
        if managed.claim == failing_managed.claim:
            raise OSError("disk unavailable")
        return reap_if_finished(managed, finished, trust_store=trust_store)

    monkeypatch.setattr(ManagedWorktree, "reap_if_finished", fail_first)

    # Do
    cleanup.schedule(failing.root)
    cleanup.schedule(other.root)

    # Assert
    assert cleanup.wait_idle(timeout=30)
    assert failing.root.is_dir()
    assert not other.root.exists()


def test_a_failed_sweep_does_not_stop_later_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup: WorktreeCleanup
) -> None:
    """*Prepare*: A startup sweep that fails while listing worktrees.
    *Do*: Sweep, then schedule an archived session's worktree.
    *Assert*: The worker survives the failure and removes the worktree.
    """
    # Prepare
    _init_repo(tmp_path)
    worktree, _ = _managed_worktree(tmp_path, "after-failed-sweep")

    def unreadable() -> tuple[ManagedWorktree, ...]:
        raise OSError("claims unreadable")

    monkeypatch.setattr(ManagedWorktree, "joined", unreadable)

    # Do
    cleanup.sweep()
    assert cleanup.wait_idle(timeout=30)
    cleanup.schedule(worktree.root)

    # Assert
    assert cleanup.wait_idle(timeout=30)
    assert not worktree.root.exists()


def test_scheduling_an_unmanaged_directory_does_nothing(
    tmp_path: Path, cleanup: WorktreeCleanup
) -> None:
    cleanup.schedule(tmp_path)

    assert cleanup.wait_idle(timeout=5)
    assert tmp_path.is_dir()


def test_releasing_the_final_session_hold_removes_an_archived_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An archived session still holds its worktree.
    *Do*: Release the session's hold the way every app-server close does.
    *Assert*: The process cleanup removes the worktree.
    """
    # Prepare
    _init_repo(tmp_path)
    worktree, managed = _managed_worktree(tmp_path, "closing")
    service = WorktreeCleanup(session_finished=_archived)
    worktrees = SessionWorktrees(housekeeping=in_process_worktree_housekeeping(service))
    managed.hold("session-a")

    # Do
    worktrees.release(worktree.root, "session-a")

    # Assert
    assert service.wait_idle(timeout=30)
    assert not worktree.root.exists()


def test_a_reap_that_fails_once_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup: WorktreeCleanup
) -> None:
    # Prepare
    _init_repo(tmp_path)
    worktree, _ = _managed_worktree(tmp_path, "flaky")
    reap_if_finished = ManagedWorktree.reap_if_finished
    attempts: list[int] = []

    def fail_once(
        target: ManagedWorktree,
        finished: SessionFinished,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> object:
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("index.lock exists")
        return reap_if_finished(target, finished, trust_store=trust_store)

    monkeypatch.setattr(ManagedWorktree, "reap_if_finished", fail_once)

    # Do
    cleanup.schedule(worktree.root)

    # Assert
    assert cleanup.wait_idle(timeout=30)
    assert len(attempts) == 2
    assert not worktree.root.exists()


def test_retries_stop_after_the_last_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup: WorktreeCleanup
) -> None:
    """A reap that keeps failing is left to the next release or startup."""
    _init_repo(tmp_path)
    worktree, _ = _managed_worktree(tmp_path, "broken")
    attempts: list[int] = []

    def always_fail(
        _target: ManagedWorktree,
        _finished: SessionFinished,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> object:
        attempts.append(1)
        raise OSError("disk unavailable")

    monkeypatch.setattr(ManagedWorktree, "reap_if_finished", always_fail)

    cleanup.schedule(worktree.root)

    assert cleanup.wait_idle(timeout=30)
    assert len(attempts) == 2
    assert worktree.root.is_dir()


@pytest.mark.parametrize("trust", ["untrusted", "session", "persisted"])
def test_background_worker_uses_injected_persisted_source_policy(
    tmp_path: Path, trust: str
) -> None:
    from vibe.core.trusted_folders import trusted_folders_manager

    root = tmp_path / "source"
    repo = _init_repo(root)
    marker = tmp_path / "clean-ran"
    repo.git.config("filter.cleanup.clean", f"echo clean >> '{marker}'; sed 's/^S://'")
    repo.git.config("filter.cleanup.smudge", "sed 's/^/S:/'")
    (root / ".gitattributes").write_text("*.txt filter=cleanup\n")
    repo.index.add([".gitattributes"])
    repo.index.commit("filter")
    store = trusted_folders_manager.for_session()
    if trust == "persisted":
        store.add_trusted(root)
    elif trust == "session":
        store.trust_for_session(root)
    # The global singleton's temporary grant must never authorize this worker.
    trusted_folders_manager.trust_for_session(root)
    # Archived, still on disk: the reap keeps a recovery record for it.
    (root / "sessions" / "background-filter").mkdir(parents=True)
    worktree, managed = _managed_worktree(root, "background-filter")
    (worktree.root / "file.txt").write_text("S:changed\n")
    marker.unlink(missing_ok=True)
    service = WorktreeCleanup(
        session_finished=_archived, retry_delays=(), trust_store=store
    )
    service.schedule(worktree.root)
    assert service.wait_idle(timeout=30)
    if trust == "persisted":
        recovery = managed.claim.read_recovery()
        assert recovery is not None
        assert marker.exists()
        assert repo.git.show(f"{recovery.snapshot_ref}:file.txt") == "changed"
    else:
        assert worktree.root.exists()
        assert (worktree.root / "file.txt").read_text() == "S:changed\n"
        assert managed.claim.read_recovery() is None
        assert not marker.exists()
    repo.close()


def _break_checkout(root: Path) -> None:
    (root / ".git").unlink()


def test_a_broken_checkout_is_reported_once_then_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: A finished worktree whose checkout lost its `.git`.
    *Do*: Reap it, sweep, and prune it, again and again, each time from a
    restarted worker.
    *Assert*: One warning, no retry scheduled, and the directory is kept.
    """
    # Prepare
    _init_repo(tmp_path)
    worktree, _ = _managed_worktree(tmp_path, "lost-git")
    _break_checkout(worktree.root)

    # Do
    with caplog.at_level("WARNING", logger="vibe"):
        for _ in range(3):
            cleanup = WorktreeCleanup(
                session_finished=_archived, retry_delays=(0.01,) * 3
            )
            cleanup.schedule(worktree.root)
            assert cleanup.wait_idle(timeout=30)
            cleanup.sweep()
            assert cleanup.wait_idle(timeout=30)
            cleanup.prune(0)

    # Assert
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert [r.getMessage() for r in warnings] == [warnings[0].getMessage()], (
        "reported more than once"
    )
    assert "checkout is broken" in warnings[0].getMessage()
    assert worktree.root.is_dir()


def test_a_broken_checkout_is_looked_at_again_once_it_changes(tmp_path: Path) -> None:
    """*Prepare*: A broken worktree already reported.
    *Do*: Repair its checkout, then reap it.
    *Assert*: The reap runs and removes it.
    """
    # Prepare
    _init_repo(tmp_path)
    worktree, _ = _managed_worktree(tmp_path, "repaired")
    git_file = (worktree.root / ".git").read_text()
    _break_checkout(worktree.root)
    cleanup = WorktreeCleanup(session_finished=_archived, retry_delays=())
    cleanup.schedule(worktree.root)
    assert cleanup.wait_idle(timeout=30)

    # Do
    (worktree.root / ".git").write_text(git_file)
    cleanup.schedule(worktree.root)

    # Assert
    assert cleanup.wait_idle(timeout=30)
    assert not worktree.root.exists()


def test_prune_skips_a_broken_checkout_and_removes_the_next_oldest(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    with WorktreeRepository.open(tmp_path) as repository:
        broken = repository.prepare_auto(suggested_name="broken")
        oldest_whole = repository.prepare_auto(suggested_name="whole")
        newest = repository.prepare_auto(suggested_name="newest")
    for prepared in (broken, oldest_whole, newest):
        managed = ManagedWorktree.at(prepared.root)
        assert managed is not None
        managed.hold("starter")
        managed.release_holder("starter")
    _break_checkout(broken.root)
    cleanup = WorktreeCleanup(session_finished=lambda _dir: False)

    # Over the limit by one: a broken checkout is skipped, as a failed
    # removal always was, so the next oldest goes in its place.
    removed = cleanup.prune(2)

    assert removed == 1
    assert broken.root.is_dir()
    assert not oldest_whole.root.exists()
    assert newest.root.is_dir()


_UNTRUSTED_REFUSALS = {
    "filters": "untrusted Git filters",
    "submodules": "untrusted submodule contents",
}


def _untrusted_repo(root: Path, kind: str) -> tuple[Repo, TrustedFoldersManager]:
    from vibe.core.trusted_folders import trusted_folders_manager

    repo = _init_repo(root)
    if kind == "filters":
        repo.git.config("filter.probe.clean", "cat")
    else:
        repo.git.update_index(
            "--add", "--cacheinfo", f"160000,{repo.head.commit.hexsha},sub"
        )
        repo.index.commit("submodule")
    store = trusted_folders_manager.for_session()
    store.add_untrusted(root)
    return repo, store


def _count_snapshots(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    snapshot = PreparedWorktree.snapshot
    attempts: list[Path] = []

    def counted(prepared: PreparedWorktree) -> str:
        attempts.append(prepared.root)
        return snapshot(prepared)

    monkeypatch.setattr(PreparedWorktree, "snapshot", counted)
    return attempts


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.parametrize("kind", ["filters", "submodules"])
def test_work_kept_for_an_untrusted_repository_is_retried_once_it_is_trusted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """*Prepare*: A finished worktree with unsaved work, in a repository whose
    untrusted Git filters or submodules stop the snapshot.
    *Do*: Reap, sweep and prune it again and again, then trust the repository.
    *Assert*: One warning that says what to trust, and no retries while
    untrusted; then it is removed.
    """
    # Prepare
    root = tmp_path / "source"
    repo, store = _untrusted_repo(root, kind)
    worktree, _ = _managed_worktree(root, "untrusted")
    (worktree.root / "file.txt").write_text("unsaved\n")
    cleanup = WorktreeCleanup(
        session_finished=_archived, retry_delays=(0.01,) * 3, trust_store=store
    )

    # Do
    with caplog.at_level("WARNING", logger="vibe"):
        for _ in range(3):
            cleanup.schedule(worktree.root)
            assert cleanup.wait_idle(timeout=30)
            cleanup.sweep()
            assert cleanup.wait_idle(timeout=30)
            cleanup.prune(0)

    # Assert
    warnings = _warnings(caplog)
    assert len(warnings) == 1, warnings
    assert _UNTRUSTED_REFUSALS[kind] in warnings[0]
    assert f"Trust {root} to let Vibe clean it up." in warnings[0]
    assert worktree.root.is_dir()

    store.add_trusted(root)
    cleanup.sweep()
    assert cleanup.wait_idle(timeout=30)
    assert not worktree.root.exists()
    repo.close()


@pytest.mark.parametrize("kind", ["filters", "submodules"])
def test_a_restarted_worker_does_not_retry_work_an_untrusted_repository_keeps(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """*Prepare*: A finished worktree an untrusted repository kept once.
    *Do*: Reap, sweep and prune it from new workers, as after each idle exit
    and in each app-server process.
    *Assert*: No other snapshot attempt and no other warning.
    """
    # Prepare
    root = tmp_path / "source"
    repo, store = _untrusted_repo(root, kind)
    worktree, _ = _managed_worktree(root, "untrusted")
    (worktree.root / "file.txt").write_text("unsaved\n")
    attempts = _count_snapshots(monkeypatch)
    with caplog.at_level("WARNING", logger="vibe"):
        first = WorktreeCleanup(
            session_finished=_archived, retry_delays=(0.01,), trust_store=store
        )
        first.schedule(worktree.root)
        assert first.wait_idle(timeout=30)

        # Do
        for _ in range(3):
            restarted = WorktreeCleanup(
                session_finished=_archived, retry_delays=(0.01,), trust_store=store
            )
            restarted.schedule(worktree.root)
            restarted.sweep()
            assert restarted.wait_idle(timeout=30)
            restarted.prune(0)

    # Assert
    assert attempts == [worktree.root]
    assert len(_warnings(caplog)) == 1, _warnings(caplog)
    assert worktree.root.is_dir()
    repo.close()


def test_a_kept_worktree_is_retried_once_its_repository_drops_the_untrusted_filter(
    tmp_path: Path,
) -> None:
    """*Prepare*: A finished worktree an untrusted repository's Git filter kept.
    *Do*: Remove the filter from the repository config, without trusting it,
    then sweep from a new worker.
    *Assert*: The snapshot now runs and the worktree is removed.
    """
    # Prepare
    root = tmp_path / "source"
    repo, store = _untrusted_repo(root, "filters")
    worktree, _ = _managed_worktree(root, "untrusted")
    (worktree.root / "file.txt").write_text("unsaved\n")
    first = WorktreeCleanup(
        session_finished=_archived, retry_delays=(), trust_store=store
    )
    first.schedule(worktree.root)
    assert first.wait_idle(timeout=30)
    assert worktree.root.is_dir()

    # Do
    repo.git.config("--unset", "filter.probe.clean")
    restarted = WorktreeCleanup(
        session_finished=_archived, retry_delays=(), trust_store=store
    )
    restarted.sweep()

    # Assert
    assert restarted.wait_idle(timeout=30)
    assert not worktree.root.exists()
    repo.close()


@pytest.mark.parametrize("kind", ["filters", "submodules"])
def test_prune_keeps_an_active_worktree_an_untrusted_repository_keeps_until_trusted(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """*Prepare*: A worktree whose session is not finished, over the retention
    limit, in a repository whose untrusted Git filters or submodules stop the
    snapshot.
    *Do*: Prune it again and again from new workers, then trust the repository
    and prune once more.
    *Assert*: One snapshot attempt and one warning while untrusted; then the
    prune removes it.
    """
    # Prepare
    root = tmp_path / "source"
    repo, store = _untrusted_repo(root, kind)
    worktree, _ = _managed_worktree(root, "active")
    (worktree.root / "file.txt").write_text("unsaved\n")
    attempts = _count_snapshots(monkeypatch)

    # Do
    with caplog.at_level("WARNING", logger="vibe"):
        removed = [
            WorktreeCleanup(
                session_finished=lambda _dir: False, trust_store=store
            ).prune(0)
            for _ in range(3)
        ]

    # Assert
    assert removed == [0, 0, 0]
    assert attempts == [worktree.root]
    warnings = _warnings(caplog)
    assert len(warnings) == 1, warnings
    assert _UNTRUSTED_REFUSALS[kind] in warnings[0]
    assert worktree.root.is_dir()

    store.add_trusted(root)
    cleanup = WorktreeCleanup(session_finished=lambda _dir: False, trust_store=store)
    assert cleanup.prune(0) == 1
    assert not worktree.root.exists()
    repo.close()


def test_a_mark_written_after_its_claim_is_deleted_leaves_nothing(
    tmp_path: Path,
) -> None:
    """*Prepare*: A worktree claim another process just deleted.
    *Do*: Write the unremovable mark a slower cleanup computed before.
    *Assert*: The claim directory is gone, not kept alive by the mark.
    """
    # Prepare
    from vibe.core.git.worktree.record import UnremovableMark

    _init_repo(tmp_path)
    _, managed = _managed_worktree(tmp_path, "deleted")
    managed.claim.delete()

    # Do
    managed.claim.write_unremovable(UnremovableMark(signature=(None,)))

    # Assert
    assert not managed.claim.directory.exists()
