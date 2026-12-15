from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import tempfile

from vibe.observability.logging import logger
from vibe.utils.session_id import shorten_session_id

SCRATCHPAD_PREFIX = "vibe-scratchpad-"
# Past this many entries a scratchpad is taken to hold a link.
_MAX_LINK_FREE_ENTRIES = 20_000


def init_scratchpad(session_id: str) -> Path | None:
    """Create a scratchpad owned by one agent-loop runtime."""
    try:
        dir_path = Path(
            tempfile.mkdtemp(
                prefix=f"{SCRATCHPAD_PREFIX}{shorten_session_id(session_id)}-"
            )
        )
        logger.debug("Scratchpad initialized at %s", dir_path)
        return dir_path
    except OSError:
        logger.warning("Failed to create scratchpad directory")
        return None


def cleanup_scratchpad(scratchpad_dir: Path | None) -> None:
    if scratchpad_dir is None:
        return
    try:
        shutil.rmtree(scratchpad_dir)
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("Failed to clean up scratchpad at %s", scratchpad_dir)


def is_scratchpad_path(path_str: str, *, scratchpad_dir: Path | None) -> bool:
    """Return whether a path is inside this runtime's scratchpad capability."""
    if scratchpad_dir is None:
        return False
    try:
        resolved = Path(path_str).expanduser().resolve()
        return _is_subpath(resolved, scratchpad_dir.resolve())
    except (ValueError, OSError):
        return False


def is_link_free_scratchpad_path(path_str: str, *, scratchpad_dir: Path) -> bool:
    """Whether ``path_str`` is in ``scratchpad_dir`` and no link can take it
    elsewhere: ``scratchpad_dir`` is a real directory holding no symlink and no
    file with another hard link, and the path is a directory or a file in it,
    or a new name in one of its directories. Unlike ``is_scratchpad_path``,
    nothing is resolved, so the answer does not depend on where links point.
    """
    path = Path(path_str).expanduser()
    try:
        if (
            ".." in path.parts
            or not _is_subpath(path, scratchpad_dir)
            or os.path.realpath(scratchpad_dir) != str(scratchpad_dir)
        ):
            return False
        pending, seen = [str(scratchpad_dir)], 0
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    seen += 1
                    if seen > _MAX_LINK_FREE_ENTRIES or entry.is_symlink():
                        return False
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.stat(follow_symlinks=False).st_nlink > 1:
                        return False
        try:
            found = path.lstat()
        except FileNotFoundError:
            return path.parent.is_dir()
        return stat.S_ISDIR(found.st_mode) or stat.S_ISREG(found.st_mode)
    except (OSError, ValueError):
        return False


def _is_subpath(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False
