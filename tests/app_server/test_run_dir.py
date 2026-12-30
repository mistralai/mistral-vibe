from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, fields, replace
import os
from pathlib import Path
import socket
import stat
import sys

import pytest

from vibe.app_server import _run_dir
from vibe.app_server._run_dir import (
    RunDirRejected,
    SharedEndpoint,
    check_private_dir,
    check_vibe_home_owner,
    machine_id,
    prepare_run_dir,
    prepare_server_cwd,
    rendezvous_key,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX run directory")


@dataclass(frozen=True)
class _Fields:
    user: str = "501"
    vibe_home: str = "/Users/ada/.vibe"
    build: str = "3.2.0+r.3fa9c1d2e4b5"
    machine_id: str = "D3A1E5F7-2B4C-4D6E-8F0A-1B2C3D4E5F60"
    boot_id: str = "8C5B3A4E-6F2D-4E8B-9A1C-2D3E4F5A6B7C"
    mount_namespace: str = ""

    def key(self) -> str:
        return rendezvous_key(
            user=self.user,
            vibe_home=self.vibe_home,
            build=self.build,
            machine_id=self.machine_id,
            boot_id=self.boot_id,
            mount_namespace=self.mount_namespace,
        )


def test_the_rendezvous_key_matches_its_test_vector() -> None:
    """The CLI computes the same key: keep this vector in its tests too.
    SHA-256 of the fields in order, each UTF-8 and followed by a NUL.
    """
    assert _Fields().key() == "90d976fb92f01d1c"


@pytest.mark.parametrize("field", [field.name for field in fields(_Fields)])
def test_every_field_changes_the_key(field: str) -> None:
    value = getattr(_Fields(), field)
    changed = replace(_Fields(), **{field: f"{value}x"})

    assert changed.key() != _Fields().key()


def test_endpoint_files_are_named_by_key(tmp_path: Path) -> None:
    endpoint = SharedEndpoint(tmp_path, "abc")

    assert endpoint.lock.name == "abc.lock"
    assert endpoint.socket.name == "abc.sock"
    assert endpoint.spawn_lock.name == "abc.spawn.lock"
    assert endpoint.server_cwd == tmp_path / "cwd"
    assert replace(endpoint, key="def").socket.name == "def.sock"


@pytest.fixture
def loose_umask() -> Iterator[None]:
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.mark.usefixtures("loose_umask")
def test_a_missing_run_dir_is_created_owner_only(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"

    prepare_run_dir(run_dir, euid=os.geteuid())

    assert _mode(run_dir) == 0o700


def test_a_run_dir_with_a_loose_mode_is_refused_and_left_as_is(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    run_dir.chmod(0o755)

    with pytest.raises(RunDirRejected, match="mode 755"):
        prepare_run_dir(run_dir, euid=os.geteuid())
    assert _mode(run_dir) == 0o755


def test_a_symlinked_run_dir_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    run_dir = tmp_path / "run"
    run_dir.symlink_to(target)

    with pytest.raises(RunDirRejected, match="symbolic link"):
        prepare_run_dir(run_dir, euid=os.geteuid())


def test_a_run_dir_that_is_a_file_is_refused(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.touch()

    with pytest.raises(RunDirRejected, match="not a directory"):
        prepare_run_dir(run_dir, euid=os.geteuid())


def test_a_run_dir_of_another_user_is_refused(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)

    with pytest.raises(RunDirRejected, match="belongs to uid"):
        prepare_run_dir(run_dir, euid=os.geteuid() + 1)


def test_a_private_dir_of_the_user_may_be_set_owner_only_instead(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "registry"
    directory.mkdir()
    directory.chmod(0o755)

    had = check_private_dir(directory, euid=os.geteuid(), fix_mode=True)

    assert had == 0o755
    assert _mode(directory) == 0o700
    assert check_private_dir(directory, euid=os.geteuid(), fix_mode=True) is None


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777])
def test_a_private_dir_others_may_write_in_is_refused_even_with_fix_mode(
    tmp_path: Path, mode: int
) -> None:
    directory = tmp_path / "registry"
    directory.mkdir()
    directory.chmod(mode)

    with pytest.raises(RunDirRejected, match="others may have written in it"):
        check_private_dir(directory, euid=os.geteuid(), fix_mode=True)
    assert _mode(directory) == mode


def test_a_private_dir_is_refused_before_its_mode_is_set(tmp_path: Path) -> None:
    directory = tmp_path / "registry"
    directory.mkdir()
    directory.chmod(0o755)

    with pytest.raises(RunDirRejected, match="belongs to uid"):
        check_private_dir(directory, euid=os.geteuid() + 1, fix_mode=True)
    assert _mode(directory) == 0o755


def test_a_vibe_home_of_another_user_is_refused(tmp_path: Path) -> None:
    """``sudo vibe`` on macOS keeps ``HOME``."""
    check_vibe_home_owner(tmp_path, euid=os.geteuid())

    with pytest.raises(RunDirRejected, match="belongs to uid"):
        check_vibe_home_owner(tmp_path, euid=os.geteuid() + 1)


def test_the_server_cwd_is_empty_and_read_only(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    prepare_run_dir(run_dir, euid=os.geteuid())

    cwd = prepare_server_cwd(SharedEndpoint(run_dir, "abc"))

    assert cwd == run_dir / "cwd"
    assert _mode(cwd) == 0o500
    assert not list(cwd.iterdir())
    # Again, as the next server finds it.
    assert prepare_server_cwd(SharedEndpoint(run_dir, "abc")) == cwd


def test_the_linux_machine_id_comes_from_its_first_readable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``sys.platform`` is pinned to Linux in tests."""
    dbus = tmp_path / "dbus-machine-id"
    dbus.write_text("0123456789abcdef0123456789abcdef\n")
    monkeypatch.setattr(
        _run_dir, "_LINUX_MACHINE_ID_FILES", (str(tmp_path / "missing"), str(dbus))
    )

    assert machine_id() == "0123456789abcdef0123456789abcdef"


def test_without_a_machine_id_the_host_name_stands_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_run_dir, "_LINUX_MACHINE_ID_FILES", (str(tmp_path / "none"),))

    assert machine_id() == socket.gethostname()
