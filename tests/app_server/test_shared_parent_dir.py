"""``$VIBE_HOME/active``, made the same way by every Vibe process: on Windows
with the user as its owner, so an elevated process never gives it to
Administrators. Native Windows checks are in ``test_shared_pipe_windows.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vibe.app_server import _turns_in_flight_peers
from vibe.app_server._shared_parent_dir import make_user_owned_dir
from vibe.app_server._turns_in_flight_peers import APP_SERVERS, _register, _unregister

_USER = "S-1-5-21-1-2-3-1001"


class _Creator:
    """``CreateDirectoryW`` as Windows answers it."""

    def __init__(self, error: OSError | None = None) -> None:
        self.created: list[tuple[Path, str]] = []
        self.error = error

    def __call__(self, path: Path, sddl: str) -> None:
        if self.error is not None:
            raise self.error
        if path.exists():
            raise FileExistsError(path)
        path.mkdir()
        self.created.append((path, sddl))


def test_on_windows_the_directory_is_made_with_the_user_as_its_owner(
    tmp_path: Path,
) -> None:
    create = _Creator()
    active = tmp_path / "home" / "active"

    make_user_owned_dir(active, user_sid=_USER, windows=True, create=create)

    assert create.created == [(active, f"O:{_USER}")]


def test_on_windows_one_that_exists_is_left_as_it_is(tmp_path: Path) -> None:
    create = _Creator()
    make_user_owned_dir(tmp_path, user_sid=_USER, windows=True, create=create)

    assert create.created == []


def test_on_windows_a_directory_that_cannot_be_made_is_an_error(tmp_path: Path) -> None:
    create = _Creator(PermissionError("denied"))

    with pytest.raises(PermissionError):
        make_user_owned_dir(
            tmp_path / "active", user_sid=_USER, windows=True, create=create
        )


def test_elsewhere_it_is_a_plain_directory(tmp_path: Path) -> None:
    create = _Creator()
    active = tmp_path / "home" / "active"

    make_user_owned_dir(active, windows=False, create=create)

    assert active.is_dir()
    assert create.created == []


def test_every_app_server_makes_active_this_way_before_it_registers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / APP_SERVERS
    made: list[tuple[Path, bool]] = []

    def make(path: Path) -> None:
        made.append((path, (registry / "server.lock").exists()))
        make_user_owned_dir(path)

    monkeypatch.setattr(_turns_in_flight_peers, "make_user_owned_dir", make)

    lock = _register(registry, "server", 1, "token", 42)
    _unregister(registry, "server", lock)

    assert made == [(tmp_path / "active", False)]


def test_an_app_server_stays_registered_when_active_cannot_be_made_the_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(path: Path) -> None:
        raise PermissionError(f"cannot set the owner of {path}")

    monkeypatch.setattr(_turns_in_flight_peers, "make_user_owned_dir", refuse)
    registry = tmp_path / APP_SERVERS

    lock = _register(registry, "server", 1, "token", 42)
    try:
        assert (registry / "server.json").is_file()
    finally:
        _unregister(registry, "server", lock)
    assert "Could not make" in caplog.text
