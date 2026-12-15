"""``$VIBE_HOME/active``, made the same way by every Vibe process.

Every multiplexed app server and the shared one register under it
(``_turns_in_flight_peers``), and a shared app server on Windows publishes its
pipe's name under it (``_shared_pipe``). That server refuses it unless the user
owns it (``check_shared_parent_dir``), but a plain ``mkdir`` from an elevated
process gives it to Administrators: one elevated Vibe run would keep every
later shared server private. So on Windows it is made with the user as its
owner, elevated or not, and the DACL it inherits from the Vibe home.
"""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import os
from pathlib import Path
import sys
from typing import Final

ACTIVE_DIR: Final = Path("active")

type DirectoryCreator = Callable[[Path, str], None]


def _windows_create_directory(path: Path, sddl: str) -> None:
    from vibe.app_server._win_security import create_directory

    create_directory(os.fspath(path), sddl)


def _windows_user_sid() -> str:
    from vibe.app_server._win_security import current_user_sid

    return current_user_sid()


def make_user_owned_dir(
    path: Path,
    *,
    user_sid: str | None = None,
    windows: bool = sys.platform == "win32",
    create: DirectoryCreator = _windows_create_directory,
) -> None:
    """Make ``path`` and its parents if missing. On Windows ``path`` gets
    ``user_sid`` (this process's user by default) as its owner. One that
    exists is left as it is: the shared server checks it, never fixes it.
    """
    if not windows:
        path.mkdir(parents=True, exist_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = user_sid if user_sid is not None else _windows_user_sid()
    with contextlib.suppress(FileExistsError):
        create(path, f"O:{owner}")


__all__ = ["ACTIVE_DIR", "make_user_owned_dir"]
