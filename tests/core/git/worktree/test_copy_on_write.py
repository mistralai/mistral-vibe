from __future__ import annotations

from collections.abc import Iterator
import errno
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading

from git import Repo
import pytest

from vibe.core.git.errors import GitError
from vibe.core.git.worktree import (
    ManagedWorktree,
    PreparedWorktree,
    WorktreeReleaseOutcome,
    WorktreeRepository,
)
import vibe.core.git.worktree.copy_on_write as copy_on_write
from vibe.core.git.worktree.copy_on_write import (
    CopyOnWriteOutcome,
    _linux,
    _refreshes,
    evict_unused,
    refresh,
    templates_root,
)
from vibe.core.git.worktree.record import WorktreeClaim
from vibe.core.trusted_folders import trusted_folders_manager

pytestmark = pytest.mark.usefixtures("host_platform")


def _can_clone_here() -> bool:
    return sys.platform in {"darwin", "linux"} and copy_on_write._clones_supported()


@pytest.fixture
def require_native_cow(host_platform: str, config_dir: Path) -> None:
    del host_platform, config_dir
    if not _can_clone_here():
        pytest.skip("Volume does not support copy-on-write cloning")


native_cow = pytest.mark.usefixtures("require_native_cow")
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux only")


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Path]:
    """A trusted clone whose origin/HEAD names main, as `git clone` leaves it."""
    origin = tmp_path / "origin"
    with Repo.init(origin, initial_branch="main") as source:
        source.config_writer().set_value("user", "name", "T").release()
        source.config_writer().set_value("user", "email", "t@example.com").release()
        (origin / "src").mkdir()
        for index in range(50):
            (origin / "src" / f"f{index}.txt").write_text(f"file {index}\n")
        script = origin / "src" / "run.sh"
        script.write_text("#!/bin/sh\necho ok\n")
        os.chmod(script, 0o755)
        os.symlink("f0.txt", origin / "src" / "link.txt")
        (origin / ".gitignore").write_text("node_modules/\n")
        source.index.add([
            ".gitignore",
            "src/run.sh",
            "src/link.txt",
            *(f"src/f{i}.txt" for i in range(50)),
        ])
        source.index.commit("initial")
    root = tmp_path / "repo"
    Repo.clone_from(str(origin), str(root)).close()
    trusted_folders_manager.trust_for_session(root)
    yield root


def _templates() -> list[str]:
    """Template checkouts and ready markers; locks stay by design."""
    root = templates_root()
    return (
        []
        if not root.exists()
        else [
            p.name
            for p in root.iterdir()
            if p.name[0] != "." and not p.name.endswith(".lock")
        ]
    )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _create(repo: Path, name: str) -> PreparedWorktree:
    with WorktreeRepository.open(repo, copy_on_write=True) as repository:
        prepared = repository.prepare(name)
    for thread in list(_refreshes.values()):
        thread.join()
    return prepared


def _fake_ficlone(dest_fd: int, src_fd: int) -> None:
    data = os.pread(src_fd, os.fstat(src_fd).st_size, 0)
    os.pwrite(dest_fd, data, 0)


@native_cow
def test_the_second_worktree_is_cloned_from_the_template_built_after_the_first(
    repo: Path,
) -> None:
    first = _create(repo, "first")
    second = _create(repo, "second")

    assert first.copy_on_write is CopyOnWriteOutcome.TEMPLATE_PENDING
    assert second.copy_on_write is CopyOnWriteOutcome.CLONED
    assert _git(second.root, "status", "--porcelain", "--untracked-files=all") == ""
    assert (second.root / "src" / "f7.txt").read_text() == "file 7\n"
    assert not (second.root / "node_modules").exists()


@native_cow
def test_a_cloned_worktree_sees_a_same_size_edit(repo: Path) -> None:
    _create(repo, "first")
    cloned = _create(repo, "second")
    _git(cloned.root, "status")

    (cloned.root / "src" / "f1.txt").write_text("file 2\n")

    assert _git(cloned.root, "status", "--porcelain") == "M src/f1.txt"


@native_cow
def test_the_stat_setting_stays_in_the_cloned_worktree(repo: Path) -> None:
    _create(repo, "first")
    cloned = _create(repo, "second")

    assert _git(cloned.root, "config", "--get", "core.checkStat") == "minimal"
    assert _git(repo, "config", "--get", "extensions.worktreeConfig") == "true"
    assert (
        subprocess.run(
            ["git", "-C", str(repo), "config", "--get", "core.checkStat"],
            capture_output=True,
        ).returncode
        == 1
    )


@native_cow
def test_a_worktree_on_another_commit_gets_that_commit(repo: Path) -> None:
    _create(repo, "first")
    (repo / "src" / "f3.txt").write_text("changed on main\n")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-qam", "next")
    head = _git(repo, "rev-parse", "HEAD")

    with WorktreeRepository.open(repo, copy_on_write=True) as repository:
        forked = repository.prepare_fork(suggested_name="fork")

    assert forked.copy_on_write is CopyOnWriteOutcome.CLONED
    assert _git(forked.root, "rev-parse", "HEAD") == head
    assert (forked.root / "src" / "f3.txt").read_text() == "changed on main\n"
    assert _git(forked.root, "status", "--porcelain", "--untracked-files=all") == ""


@native_cow
def test_an_untrusted_repository_is_not_cloned_or_changed(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    with Repo.init(root, initial_branch="main") as plain:
        (root / "a.txt").write_text("a\n")
        plain.index.add(["a.txt"])
        plain.index.commit("initial")

    created = _create(root, "wt")

    assert created.copy_on_write is CopyOnWriteOutcome.UNSUPPORTED
    assert not _templates()
    assert (
        subprocess.run(
            ["git", "-C", str(root), "config", "--get", "extensions.worktreeConfig"],
            capture_output=True,
        ).returncode
        == 1
    )


@native_cow
def test_a_repository_with_core_worktree_set_keeps_its_config(repo: Path) -> None:
    _git(repo, "config", "core.worktree", str(repo))

    created = _create(repo, "wt")

    assert created.copy_on_write is CopyOnWriteOutcome.UNSUPPORTED
    assert "extensions.worktreeconfig" not in _git(repo, "config", "--list", "--local")
    assert not _templates()
    assert _git(created.root, "status", "--porcelain") == ""


def test_the_template_is_neither_a_session_checkout_nor_managed(repo: Path) -> None:
    with WorktreeRepository.open(repo) as repository:
        refresh(repo, repository.bucket)
        template = templates_root() / repository.bucket
        assert (template / ".git").is_file()
        assert all(root != template for root, _ in repository.checkouts())
        assert all(worktree.root != template for worktree in repository.linked())
    assert ManagedWorktree.at(template) is None


def test_the_template_follows_the_remote_default_beside_a_local_namesake(
    repo: Path,
) -> None:
    remote_main = _git(repo, "rev-parse", "refs/remotes/origin/main")
    _git(
        repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "local",
    )
    _git(repo, "branch", "origin/main")

    with WorktreeRepository.open(repo) as repository:
        refresh(repo, repository.bucket)
        template = templates_root() / repository.bucket

    assert _git(template, "rev-parse", "HEAD") == remote_main


def test_the_flag_off_creates_as_before(repo: Path) -> None:
    with WorktreeRepository.open(repo) as repository:
        created = repository.prepare("plain")

    assert created.copy_on_write is None
    assert not _templates()


def test_a_volume_that_cannot_clone_leaves_the_repository_unchanged(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = copy_on_write._backend()
    if backend is not None:

        def no_clones(scratch: Path) -> None:
            raise OSError(errno.EOPNOTSUPP, "Operation not supported", str(scratch))

        monkeypatch.setattr(backend, "probe", no_clones)

    created = _create(repo, "wt")

    assert created.copy_on_write is CopyOnWriteOutcome.UNSUPPORTED
    assert "extensions.worktreeconfig" not in _git(repo, "config", "--list", "--local")
    assert not _templates()


@native_cow
def test_the_template_goes_with_the_last_worktree_of_its_repository(repo: Path) -> None:
    first = _create(repo, "first")
    second = _create(repo, "second")
    template = templates_root() / first.root.parent.name
    assert (template / ".git").is_file()

    for created in (first, second):
        managed = ManagedWorktree.at(created.root)
        assert managed is not None
        managed.claim.finish_starting()
        release = managed.release()
        assert release.outcome is WorktreeReleaseOutcome.REMOVED
        ManagedWorktree.empty_trash()
        assert template.exists() is (created is first)

    assert not _templates()
    assert "templates" not in _git(repo, "worktree", "list")


@native_cow
def test_concurrent_creations_all_see_that_the_volume_clones() -> None:
    results: list[bool] = []
    start = threading.Barrier(16)

    def probe() -> None:
        start.wait()
        results.append(copy_on_write._clones_supported())

    threads = [threading.Thread(target=probe) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == [True] * 16
    assert not any(templates_root().iterdir())


@native_cow
def test_a_template_evicted_by_a_process_that_died_is_deleted_by_the_next_sweep(
    repo: Path,
) -> None:
    _create(repo, "first")
    _create(repo, "second")

    evict_unused(set())
    assert not _templates()
    assert any(WorktreeClaim.trash_root().iterdir())

    ManagedWorktree.empty_trash()

    assert not any(WorktreeClaim.trash_root().iterdir())


@native_cow
def test_an_error_while_checking_eligibility_falls_back_to_a_normal_checkout(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_config(_git: object) -> bool:
        raise GitError("could not lock config file")

    monkeypatch.setattr(copy_on_write, "_enable_worktree_config", failing_config)

    created = _create(repo, "wt")

    assert created.copy_on_write is CopyOnWriteOutcome.UNSUPPORTED
    assert _git(created.root, "status", "--porcelain") == ""
    assert (created.root / "src" / "f1.txt").read_text() == "file 1\n"


@native_cow
def test_eviction_keeps_the_lock_a_waiting_refresh_holds(repo: Path) -> None:
    """A refresh blocked on the lock rebuilds the template after eviction
    returns. Eviction finds templates through their lock files, so deleting the
    lock would hide that rebuilt template from every later sweep.
    """
    created = _create(repo, "first")
    lock = templates_root() / f"{created.root.parent.name}.lock"
    assert lock.is_file()

    evict_unused(set())

    assert lock.is_file()
    assert not _templates()


@pytest.fixture
def clones_or_fake_reflinks(
    host_platform: str, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native clones where the volume has them, else Linux reflinks faked."""
    del host_platform, config_dir
    if _can_clone_here():
        return
    if sys.platform != "linux":
        pytest.skip("Volume does not support copy-on-write cloning")
    monkeypatch.setattr(_linux, "_ioctl_ficlone", _fake_ficlone)
    monkeypatch.setattr(_linux, "_filesystem_magic", lambda _p: 0x58465342)


clones = pytest.mark.usefixtures("clones_or_fake_reflinks")


@clones
def test_parallel_creations_all_clone_while_another_clone_reads_the_template(
    repo: Path,
) -> None:
    """A clone in flight holds the template shared: a parallel creation still
    clones, and the refresh that follows a creation does not hold it up.
    """
    created = _create(repo, "first")
    _create(repo, "second")
    template = copy_on_write._Template(created.root.parent.name)

    with template.locked(blocking=False, shared=True) as held:
        assert held
        with WorktreeRepository.open(repo, copy_on_write=True) as repository:
            third = repository.prepare("third")

    for thread in list(_refreshes.values()):
        thread.join()
    assert third.copy_on_write is CopyOnWriteOutcome.CLONED
    assert _git(third.root, "status", "--porcelain", "--untracked-files=all") == ""


@clones
def test_a_creation_does_not_clone_a_template_a_refresh_is_rewriting(
    repo: Path,
) -> None:
    created = _create(repo, "first")
    _create(repo, "second")
    template = copy_on_write._Template(created.root.parent.name)

    with template.locked(blocking=False) as held:
        assert held
        with WorktreeRepository.open(repo, copy_on_write=True) as repository:
            third = repository.prepare("third")

    for thread in list(_refreshes.values()):
        thread.join()
    assert third.copy_on_write is CopyOnWriteOutcome.TEMPLATE_PENDING
    assert _git(third.root, "status", "--porcelain") == ""


@clones
def test_a_refresh_that_must_rebuild_waits_for_clones_reading_the_template(
    repo: Path,
) -> None:
    created = _create(repo, "first")
    _create(repo, "second")
    bucket = created.root.parent.name
    template = copy_on_write._Template(bucket)
    origin = repo.parent / "origin"
    (origin / "src" / "f0.txt").write_text("changed\n")
    _git(origin, "commit", "-qam", "next")
    _git(repo, "fetch", "-q")

    with template.locked(blocking=False, shared=True) as held:
        assert held
        rebuild = threading.Thread(target=refresh, args=(repo, bucket))
        rebuild.start()
        rebuild.join(timeout=0.5)
        assert rebuild.is_alive()
        assert template.ready

    rebuild.join()
    assert template.ready
    assert (template.path / "src" / "f0.txt").read_text() == "changed\n"


@linux_only
def test_linux_reflink_clones_tree_preserving_mode_symlinks_and_mtime(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_linux, "_ioctl_ficlone", _fake_ficlone)
    monkeypatch.setattr(_linux, "_filesystem_magic", lambda _p: 0x58465342)

    first = _create(repo, "first")
    second = _create(repo, "second")

    assert first.copy_on_write is CopyOnWriteOutcome.TEMPLATE_PENDING
    assert second.copy_on_write is CopyOnWriteOutcome.CLONED
    assert _git(second.root, "status", "--porcelain", "--untracked-files=all") == ""
    assert (second.root / "src" / "f7.txt").read_text() == "file 7\n"
    assert stat.S_IMODE((second.root / "src" / "run.sh").lstat().st_mode) == 0o755
    assert os.readlink(second.root / "src" / "link.txt") == "f0.txt"

    template = templates_root() / second.root.parent.name
    assert (second.root / "src" / "f7.txt").lstat().st_mtime_ns == (
        template / "src" / "f7.txt"
    ).lstat().st_mtime_ns

    (second.root / "src" / "f1.txt").write_text("file 2\n")
    assert _git(second.root, "status", "--porcelain") == "M src/f1.txt"


@linux_only
def test_linux_reflink_fork_onto_newer_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_linux, "_ioctl_ficlone", _fake_ficlone)
    monkeypatch.setattr(_linux, "_filesystem_magic", lambda _p: 0x58465342)

    _create(repo, "first")
    (repo / "src" / "f3.txt").write_text("changed on main\n")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-qam", "next")
    head = _git(repo, "rev-parse", "HEAD")

    with WorktreeRepository.open(repo, copy_on_write=True) as repository:
        forked = repository.prepare_fork(suggested_name="fork")

    assert forked.copy_on_write is CopyOnWriteOutcome.CLONED
    assert _git(forked.root, "rev-parse", "HEAD") == head
    assert (forked.root / "src" / "f3.txt").read_text() == "changed on main\n"
    assert _git(forked.root, "status", "--porcelain", "--untracked-files=all") == ""


@linux_only
def test_linux_btrfs_subvolume_snapshot_replaces_target_and_keeps_git_pointer(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subvol_inodes: set[int] = set()
    destroyed: list[Path] = []

    def create_subvol(path: Path) -> None:
        path.mkdir()
        subvol_inodes.add(path.lstat().st_ino)

    def create_snap(source: Path, destination: Path) -> None:
        assert source.lstat().st_ino in subvol_inodes
        shutil.copytree(source, destination, symlinks=True)
        subvol_inodes.add(destination.lstat().st_ino)

    def is_subvol(path: Path) -> bool:
        try:
            return path.lstat().st_ino in subvol_inodes
        except OSError:
            return False

    def destroy_subvol(path: Path) -> bool:
        ino = path.lstat().st_ino
        if ino not in subvol_inodes:
            return False
        shutil.rmtree(path)
        subvol_inodes.discard(ino)
        destroyed.append(path)
        return True

    monkeypatch.setattr(_linux, "_ioctl_ficlone", _fake_ficlone)
    monkeypatch.setattr(
        _linux, "_filesystem_magic", lambda _p: _linux._BTRFS_SUPER_MAGIC
    )
    monkeypatch.setattr(_linux, "_btrfs_create_subvolume", create_subvol)
    monkeypatch.setattr(_linux, "_btrfs_create_snapshot", create_snap)
    monkeypatch.setattr(_linux, "_is_btrfs_subvolume", is_subvol)
    monkeypatch.setattr(_linux, "_btrfs_destroy_subvolume", destroy_subvol)

    first = _create(repo, "first")
    second = _create(repo, "second")

    assert first.copy_on_write is CopyOnWriteOutcome.TEMPLATE_PENDING
    assert second.copy_on_write is CopyOnWriteOutcome.CLONED
    assert second.root.lstat().st_ino in subvol_inodes
    assert _git(second.root, "status", "--porcelain", "--untracked-files=all") == ""
    assert (second.root / "src" / "f7.txt").read_text() == "file 7\n"

    template = templates_root() / second.root.parent.name
    assert (second.root / ".git").read_text() != (template / ".git").read_text()

    managed = ManagedWorktree.at(second.root)
    assert managed is not None
    managed.claim.finish_starting()
    release = managed.release()
    assert release.outcome is WorktreeReleaseOutcome.REMOVED
    ManagedWorktree.empty_trash()
    assert not second.root.exists()
    assert any(path.parent == WorktreeClaim.trash_root() for path in destroyed)


@linux_only
def test_linux_btrfs_snapshot_falls_back_to_reflink_when_subvol_probe_fails(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_subvol(_path: Path) -> None:
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(_linux, "_ioctl_ficlone", _fake_ficlone)
    monkeypatch.setattr(
        _linux, "_filesystem_magic", lambda _p: _linux._BTRFS_SUPER_MAGIC
    )
    monkeypatch.setattr(_linux, "_btrfs_create_subvolume", fail_subvol)

    assert copy_on_write._detect_strategy() is _linux._REFLINK

    first = _create(repo, "first")
    second = _create(repo, "second")

    assert first.copy_on_write is CopyOnWriteOutcome.TEMPLATE_PENDING
    assert second.copy_on_write is CopyOnWriteOutcome.CLONED
    assert _git(second.root, "status", "--porcelain", "--untracked-files=all") == ""


@linux_only
def test_linux_btrfs_snapshot_failure_restores_target_and_falls_back(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subvolumes: set[Path] = set()

    def create_subvol(path: Path) -> None:
        path.mkdir()
        subvolumes.add(path.resolve())

    def fail_snap_after_probe(source: Path, destination: Path) -> None:
        if ".probe-" in str(destination):
            shutil.copytree(source, destination, symlinks=True)
            subvolumes.add(destination.resolve())
            return
        raise OSError(errno.ENOSPC, "No space left on device")

    def is_subvol(path: Path) -> bool:
        return path.resolve() in subvolumes

    def destroy_subvol(path: Path) -> bool:
        resolved = path.resolve()
        if resolved not in subvolumes:
            return False
        shutil.rmtree(path)
        subvolumes.discard(resolved)
        return True

    monkeypatch.setattr(_linux, "_ioctl_ficlone", _fake_ficlone)
    monkeypatch.setattr(
        _linux, "_filesystem_magic", lambda _p: _linux._BTRFS_SUPER_MAGIC
    )
    monkeypatch.setattr(_linux, "_btrfs_create_subvolume", create_subvol)
    monkeypatch.setattr(_linux, "_btrfs_create_snapshot", fail_snap_after_probe)
    monkeypatch.setattr(_linux, "_is_btrfs_subvolume", is_subvol)
    monkeypatch.setattr(_linux, "_btrfs_destroy_subvolume", destroy_subvol)

    _create(repo, "first")
    second = _create(repo, "second")

    assert second.copy_on_write is CopyOnWriteOutcome.FAILED
    assert _git(second.root, "status", "--porcelain", "--untracked-files=all") == ""
    assert (second.root / "src" / "f7.txt").read_text() == "file 7\n"


@linux_only
def test_linux_reflink_clears_partial_cp_leftovers_before_python_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = tmp_path / "template"
    target = tmp_path / "target"
    (template / "ro" / "nested").mkdir(parents=True)
    (template / "ro" / "nested" / "a.txt").write_text("hello\n")
    (template / ".git").write_text("gitdir: /template\n")
    target.mkdir()
    (target / ".git").write_text("gitdir: /target\n")

    def partial_cp(src: Path, dst: Path) -> bool:
        del src
        (dst / "ro" / "nested").mkdir(parents=True)
        (dst / "ro" / "nested" / "stale.txt").write_text("stale\n")
        os.chmod(dst / "ro" / "nested", 0o555)
        os.chmod(dst / "ro", 0o555)
        return False

    monkeypatch.setattr(_linux, "_clone_tree_cp", partial_cp)
    monkeypatch.setattr(_linux, "_ioctl_ficlone", _fake_ficlone)

    _linux._clone_tree(template, target)

    assert (target / ".git").read_text() == "gitdir: /target\n"
    assert (target / "ro" / "nested" / "a.txt").read_text() == "hello\n"
    assert not (target / "ro" / "nested" / "stale.txt").exists()


@linux_only
def test_linux_index_clone_falls_back_to_copy_when_repo_fs_lacks_ficlone(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_clone_file = _linux._clone_file

    def clone_file_except_index(source: Path, destination: Path) -> None:
        if source.name == "index":
            raise OSError(errno.EOPNOTSUPP, "Operation not supported", str(source))
        real_clone_file(source, destination)

    monkeypatch.setattr(_linux, "_ioctl_ficlone", _fake_ficlone)
    monkeypatch.setattr(_linux, "_clone_file", clone_file_except_index)
    monkeypatch.setattr(_linux, "_filesystem_magic", lambda _p: 0x58465342)

    first = _create(repo, "first")
    second = _create(repo, "second")

    assert first.copy_on_write is CopyOnWriteOutcome.TEMPLATE_PENDING
    assert second.copy_on_write is CopyOnWriteOutcome.CLONED
    assert _git(second.root, "status", "--porcelain", "--untracked-files=all") == ""


@linux_only
def test_linux_btrfs_probe_cleanup_error_still_falls_back_to_reflink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_subvols: list[Path] = []

    def create_subvol(path: Path) -> None:
        path.mkdir()
        created_subvols.append(path)

    def create_snap(source: Path, destination: Path) -> None:
        del source
        destination.mkdir()
        created_subvols.append(destination)

    def fail_remove(path: Path) -> None:
        raise OSError(errno.EPERM, "Operation not permitted", str(path))

    real_rmtree = shutil.rmtree

    def rmtree_refuses_subvols(
        path: Path | str, *args: object, **kwargs: object
    ) -> None:
        p = Path(path)
        if any(subvol == p or subvol.is_relative_to(p) for subvol in created_subvols):
            if kwargs.get("ignore_errors"):
                return
            raise OSError(errno.EPERM, "Operation not permitted", str(p))
        real_rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(_linux, "_ioctl_ficlone", _fake_ficlone)
    monkeypatch.setattr(
        _linux, "_filesystem_magic", lambda _p: _linux._BTRFS_SUPER_MAGIC
    )
    monkeypatch.setattr(_linux, "_btrfs_create_subvolume", create_subvol)
    monkeypatch.setattr(_linux, "_btrfs_create_snapshot", create_snap)
    monkeypatch.setattr(_linux, "remove_tree", fail_remove)
    monkeypatch.setattr(shutil, "rmtree", rmtree_refuses_subvols)

    assert copy_on_write._detect_strategy() is _linux._REFLINK


def test_template_refresh_runs_in_the_scheduling_session_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The refresh runs git on its own thread: the session's git, so its
    # environment, must come along.
    from vibe.utils.session_environment import (
        SessionEnvironment,
        current_session_environment,
        using_session_environment,
    )

    seen: list[SessionEnvironment | None] = []
    refreshes: dict[str, threading.Thread] = {}
    monkeypatch.setattr(copy_on_write, "_refreshes", refreshes)
    monkeypatch.setattr(copy_on_write, "_backend", lambda: _linux)
    monkeypatch.setattr(
        copy_on_write,
        "refresh",
        lambda *_args: seen.append(current_session_environment()),
    )
    client = SessionEnvironment.from_client({"PATH": str(tmp_path)}, tmp_path)

    with using_session_environment(client):
        copy_on_write.schedule_refresh(tmp_path, "session-bucket", None)
    refreshes["session-bucket"].join(timeout=10)

    assert seen == [client]
