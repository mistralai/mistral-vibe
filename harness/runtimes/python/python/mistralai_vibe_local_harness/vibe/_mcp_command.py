"""The program an MCP stdio server starts, looked up on the PATH it starts with.

Kept apart from the transport, which imports the MCP SDK: the Runtime looks a
server's program up without starting anything.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
from typing import Final

from mistralai_vibe_local_harness.vibe._mcp_models import MCPCommandNotFound

# The MCP SDK's own order on Windows (``get_windows_executable_command``): the
# name as written, then its common script and executable forms.
_WINDOWS_SUFFIXES: Final = ("", ".cmd", ".bat", ".exe", ".ps1")
_WINDOWS_PROCESS_SUFFIXES: Final = frozenset({".cmd", ".bat", ".exe"})
# Enough of a script's first line to read its ``#!`` interpreter.
_SHEBANG_BYTES: Final = 256


def names_a_path(command: str) -> bool:
    """Whether ``command`` is written as a path, which is never looked up."""
    return os.sep in command or (os.altsep is not None and os.altsep in command)


def not_found_message(command: str) -> str:
    return f"MCP stdio server command {command!r} was not found on the session PATH"


def stdio_command(command: str, search_path: str | None) -> str:
    """The program a stdio server starts: ``command`` as written, or, given a
    ``search_path``, the absolute path a bare name has on it.

    A bare name ``search_path`` does not find is refused: left as written,
    the MCP SDK and ``CreateProcess`` would search this process's ``PATH`` on
    Windows, not the one the server starts with.
    """
    if search_path is None or names_a_path(command):
        return command
    if sys.platform == "win32":
        return _windows_program(command, search_path)
    return _posix_program(command, search_path)


def _posix_program(command: str, search_path: str) -> str:
    """The first ``command`` on ``search_path`` that ``exec`` would start.

    As ``exec`` does, a candidate that cannot run (not executable, or a script
    whose ``#!`` interpreter is missing) is passed over for the next one.
    Unlike it, relative and empty entries are skipped: a program is never
    looked up relative to a working folder.
    """
    unrunnable: str | None = None
    for folder in search_path.split(os.pathsep):
        if not os.path.isabs(folder):
            continue
        path = os.path.join(folder, command)
        if not os.path.isfile(path):
            continue
        if _runs(path):
            return path
        unrunnable = unrunnable or path
    if unrunnable is not None:
        raise MCPCommandNotFound(
            f"MCP stdio server command {command!r} was found on the session PATH"
            f" at {unrunnable!r}, but it cannot run: it is not executable, or"
            " its #! interpreter is missing"
        )
    raise MCPCommandNotFound(not_found_message(command))


def _runs(path: str) -> bool:
    if not os.access(path, os.X_OK):
        return False
    try:
        with open(path, "rb") as file:
            head = file.read(_SHEBANG_BYTES)
    except OSError:
        # Executable but unreadable: a binary ``exec`` can start, as only
        # ``exec`` can tell.
        return True
    if not head.startswith(b"#!"):
        return True
    # Only the interpreter itself is checked. Its arguments (the program
    # ``#!/usr/bin/env`` runs) and the line's ending (a ``\r`` before it) are
    # left to ``exec``, which starts such a file and lets it fail.
    interpreter = head[2:].split(b"\n", 1)[0].split(maxsplit=1)
    return bool(interpreter) and os.access(os.fsdecode(interpreter[0]), os.X_OK)


def _windows_program(command: str, search_path: str) -> str:
    # Each folder by its own path: given a bare name, ``shutil.which`` on
    # Windows searches the process working directory first. A relative
    # folder would name one under it too.
    folders = [
        folder
        for folder in (entry.strip('"') for entry in search_path.split(os.pathsep))
        # Not ``os.path.isabs``: on Windows a folder with a root but no drive
        # is on this process's current drive.
        if Path(folder).is_absolute()
    ]
    for suffix in _windows_suffixes():
        for folder in folders:
            path = os.path.join(folder, command + suffix)
            if suffix:
                if os.path.isfile(path):
                    return path
            elif found := shutil.which(path):
                return found
    raise MCPCommandNotFound(not_found_message(command))


def _windows_suffixes() -> tuple[str, ...]:
    """The forms of a bare name tried, in order.

    A suffixed form is probed as a file: ``shutil.which`` would only add
    ``PATHEXT`` to it, and whether it also tries it as written varies with
    the Python version. ``.ps1``, which ``CreateProcess`` cannot start,
    counts only when ``PATHEXT`` lists it. The name as written takes its
    ``PATHEXT`` forms.
    """
    pathext = {ext.lower() for ext in os.environ.get("PATHEXT", "").split(os.pathsep)}
    return tuple(
        suffix
        for suffix in _WINDOWS_SUFFIXES
        if not suffix or suffix in _WINDOWS_PROCESS_SUFFIXES or suffix in pathext
    )


__all__ = ["names_a_path", "not_found_message", "stdio_command"]
