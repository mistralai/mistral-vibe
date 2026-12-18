"""The program an MCP stdio server starts: a bare name looked up on the PATH
it starts with, a relative path taken under the folder it starts in.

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
from mistralai_vibe_local_harness.vibe._windows_path import absolute_path_folders

# The MCP SDK's own order on Windows (``get_windows_executable_command``): the
# name as written, then its common script and executable forms.
_WINDOWS_SUFFIXES: Final = ("", ".cmd", ".bat", ".exe", ".ps1")
_WINDOWS_PROCESS_SUFFIXES: Final = frozenset({".cmd", ".bat", ".exe"})
# Enough of a script's first line to read its ``#!`` interpreter.
_SHEBANG_BYTES: Final = 256


def names_a_path(command: str) -> bool:
    """Whether ``command`` is written as a path, which is never looked up."""
    return os.sep in command or (os.altsep is not None and os.altsep in command)


def names_a_relative_path(command: str) -> bool:
    """Whether ``command`` is written as a path its working folder completes.

    Only a path with neither a drive nor a root: on Windows, ``C:tools\\mcp``
    is completed from this process's folder on ``C:``, and ``\\tools\\mcp`` from
    its current drive, never from the server's folder, so both are left as
    written, as an absolute path is.
    """
    path = Path(command)
    return names_a_path(command) and not path.drive and not path.root


def working_folder(cwd: Path | None) -> str:
    """The folder a stdio server starts in, by an absolute path: its
    ``cwd``, or this process's.

    Absolute, so a program found under it names the same file once the
    server has started in it: under a relative ``cwd``, ``rel/./mcp.sh``
    would name ``rel/rel/mcp.sh``. Completed as the system enters ``cwd``:
    on POSIX not normalized, as a ``..`` there follows the symbolic link
    before it; on Windows by ``abspath``, as Win32 removes a ``..`` by its
    text and completes a path on a drive but not its folder (``C:tools``),
    or with a root but no drive (``\\tools``), from this process's.
    """
    try:
        if cwd is None:
            return os.getcwd()
        folder = str(cwd)
        if sys.platform == "win32":
            return os.path.abspath(folder)
        return folder if os.path.isabs(folder) else os.path.join(os.getcwd(), folder)
    except OSError:
        # This process's folder is gone: nothing under it can start.
        return str(cwd) if cwd is not None else os.curdir


def not_found_message(command: str) -> str:
    return f"MCP stdio server command {command!r} was not found on the session PATH"


def path_not_found_message(command: str, folder: str) -> str:
    return (
        f"MCP stdio server command {command!r} was not found in its working"
        f" folder {folder!r}"
    )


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


def path_program(command: str, folder: str) -> str:
    """The absolute path of the file ``command``, written as a relative path,
    names under ``folder``, the server's working folder.

    Its descriptors, its pooled process and its start use this path, so
    servers started in different folders never share one. Left as written,
    ``CreateProcess`` would complete it under this process's working
    directory on Windows. A path that names no file there is refused, as a
    bare name its search path does not find, and so, on POSIX, is a file
    that cannot run (no ``chmod +x``, or a missing ``#!`` interpreter).
    """
    if sys.platform == "win32":
        found = _windows_find(command, [folder])
    else:
        path = os.path.join(folder, command)
        found = path if os.path.isfile(path) else None
        if found is not None and not _runs(found):
            raise MCPCommandNotFound(
                _cannot_run_message(command, f"in its working folder at {found!r}")
            )
    if found is None:
        raise MCPCommandNotFound(path_not_found_message(command, folder))
    return found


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
            _cannot_run_message(command, f"on the session PATH at {unrunnable!r}")
        )
    raise MCPCommandNotFound(not_found_message(command))


def _cannot_run_message(command: str, where: str) -> str:
    return (
        f"MCP stdio server command {command!r} was found {where}, but it cannot"
        " run: it is not executable, or its #! interpreter is missing"
    )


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
    if found := _windows_find(command, absolute_path_folders(search_path)):
        return found
    raise MCPCommandNotFound(not_found_message(command))


def _windows_find(command: str, folders: list[str]) -> str | None:
    """The first form of ``command`` in ``folders``, as the MCP SDK tries them."""
    for suffix in _windows_suffixes():
        for folder in folders:
            path = os.path.join(folder, command + suffix)
            if suffix:
                if os.path.isfile(path):
                    return path
            elif found := shutil.which(path):
                return found
    return None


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


__all__ = [
    "names_a_path",
    "names_a_relative_path",
    "not_found_message",
    "path_not_found_message",
    "path_program",
    "stdio_command",
    "working_folder",
]
