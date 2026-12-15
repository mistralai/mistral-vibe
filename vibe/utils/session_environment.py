"""The environment a session runs with, when it is not the process's own.

A shared app server serves several terminals from one process, so its own
environment is the first terminal's. Each client sends its environment at
``initialize``, and every session that connection opens runs with it: the
processes the server starts for the session (commands, hooks, MCP servers,
``git`` and ``gh``) and every variable the server reads on its behalf (API
keys, ``VIBE_*`` settings). Without one, the process environment applies, as
in a private app server.

The environment is held in memory only. Asyncio tasks and ``to_thread``
workers inherit the context variable, so work a connection starts keeps its
environment; work the runtime runs outside that context gets it explicitly.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import sys
from types import MappingProxyType

# The server's own variables, which no session may set or see: the endpoint,
# run directory and build of the shared server, and how the CLI launches it.
PRIVATE_VARIABLE_PREFIXES = ("VIBE_APP_SERVER_", "VIBE_SHARED_")


# The settings that apply to the whole process, as the config fields the
# ``VIBE_*`` settings layer reads: TLS trust and client certificate, and the log
# level. They come from the environment of the process, never a session's.
PROCESS_WIDE_SETTINGS = frozenset({
    "ENABLE_SYSTEM_TRUST_STORE",
    "CLIENT_CERT",
    "CLIENT_KEY",
    "CLIENT_KEY_PASSPHRASE",
    "LOG_LEVEL",
})


def environ_snapshot() -> dict[str, str]:
    """Copy ``os.environ`` while another thread may delete a variable.

    ``dict(os.environ)`` and ``os.environ.items()`` list the names, then read each
    one, so a variable deleted in between raises ``KeyError``. On Windows GitPython
    sets and deletes ``NoDefaultCurrentDirectoryInExePath`` around every git process
    it starts, on whichever thread runs git; this omits such a variable instead.
    """
    return {
        name: value
        for name in list(os.environ)
        if (value := os.environ.get(name)) is not None
    }


def is_private_variable(name: str) -> bool:
    upper = name.upper()
    return upper.startswith(PRIVATE_VARIABLE_PREFIXES)


def is_process_wide_setting(name: str) -> bool:
    """Whether ``name`` sets one of ``PROCESS_WIDE_SETTINGS``.

    ``VIBE_<FIELD>`` or ``VIBE_<FIELD>__<NESTED>``, in any case.
    """
    upper = name.upper()
    if not upper.startswith("VIBE_"):
        return False
    return upper[len("VIBE_") :].split("__", 1)[0] in PROCESS_WIDE_SETTINGS


class _WindowsVariables(Mapping[str, str]):
    """Variables whose names ignore case, as ``os.environ``'s do on Windows:
    a client sends ``Path``, and ``PATH`` finds it.
    """

    def __init__(self, variables: Mapping[str, str]) -> None:
        self._values = {name.upper(): value for name, value in variables.items()}

    def __getitem__(self, name: str) -> str:
        return self._values[name.upper()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name.upper() in self._values


def _client_folder(cwd: str | Path) -> Path:
    """``cwd`` resolved, or as the client sent it when it cannot be: a
    symlink loop, or a folder the server may not read. A client that cannot
    have its folder resolved still connects.
    """
    try:
        return Path(cwd).resolve()
    except (OSError, RuntimeError):
        return Path(cwd)


@dataclass(frozen=True, slots=True)
class SessionEnvironment:
    """A client's environment and the folder it was started in.

    ``vars`` never holds the server's private variables. ``cwd`` only stands
    in for the process's folder before a session exists: a session runs in
    its own folder.
    """

    vars: Mapping[str, str] = field(repr=False)
    cwd: Path | None = None

    @classmethod
    def from_client(
        cls, variables: Mapping[str, str], cwd: str | Path | None = None
    ) -> SessionEnvironment:
        kept = {
            name: value
            for name, value in variables.items()
            if not is_private_variable(name) and not name.startswith("=")
        }
        held: Mapping[str, str] = (
            _WindowsVariables(kept)
            if sys.platform == "win32"
            else MappingProxyType(kept)
        )
        # Resolved once here, so every reader of ``fallback_cwd()`` sees the
        # same folder: one spelled through a symlink or ``..`` is not a
        # second project to the trust store, the project layer or worktrees.
        # Resolving reads the file system: a server's loop calls this off
        # itself (``asyncio.to_thread``).
        return cls(vars=held, cwd=None if cwd is None else _client_folder(cwd))

    def settings_variables(self) -> dict[str, str]:
        """What the ``VIBE_*`` settings layer reads for this session: its own
        variables, except the process-wide settings, which stay the process's.
        """
        return {
            **{
                name: value
                for name, value in self.vars.items()
                if not is_process_wide_setting(name)
            },
            **{
                name: value
                for name, value in environ_snapshot().items()
                if is_process_wide_setting(name)
            },
        }

    def get(self, name: str) -> str | None:
        return self.vars.get(name)

    def environ(self) -> Mapping[str, str]:
        """What its sessions' children start from: its variables."""
        return self.vars


_session_environment: ContextVar[SessionEnvironment | None] = ContextVar(
    "session_environment", default=None
)


@contextmanager
def using_session_environment(environment: SessionEnvironment | None) -> Iterator[None]:
    """Run the code inside with ``environment``; ``None`` is the process's."""
    token = _session_environment.set(environment)
    try:
        yield
    finally:
        _session_environment.reset(token)


def current_session_environment() -> SessionEnvironment | None:
    return _session_environment.get()


def session_environ() -> Mapping[str, str]:
    """The environment of the session running here, else the process's.

    The base of every subprocess started on behalf of a session, and where
    every variable read on its behalf comes from. The process's is
    ``child_process_environ()``: without the ``$VIBE_HOME/.env`` values loaded
    at start that the file no longer holds.
    """
    return base_environ_for(_session_environment.get())()


def base_environ_for(
    environment: SessionEnvironment | None,
) -> Callable[[], Mapping[str, str]]:
    """What the children of a session with ``environment`` start from, read
    at each start: the client's variables, else the process's
    ``child_process_environ()``, so a credential withdrawn since reaches
    the next child.
    """
    if environment is not None:
        # A bound method: two reads of one session's base compare equal.
        return environment.environ
    # Lazy: ``api_keys`` imports this module.
    from vibe.utils.api_keys import child_process_environ

    return child_process_environ


def session_search_path() -> str | None:
    """Where a program the session running here starts is looked up: the
    absolute folders of its client's ``PATH``, or of the OS default
    (``os.defpath``) when it sent none. ``None`` without a session
    environment: the process's ``PATH``.

    For ``shutil.which(name, path=...)``. ``subprocess`` with ``env=`` already
    searches the child's ``PATH`` on POSIX, but an explicit lookup searches
    the process's, and so does Windows' ``CreateProcess``: on a shared server,
    the first terminal's, which may hold another binary or version. A
    relative folder is dropped: here it would name one under the server's
    working folder, not the client's (Windows' ``os.defpath`` starts with
    ``.``).
    """
    environment = current_session_environment()
    if environment is None:
        return None
    # Windows allows a quoted folder; ``shutil.which`` would keep the quotes.
    folders = (
        entry.strip('"')
        for entry in environment.vars.get("PATH", os.defpath).split(os.pathsep)
    )
    # ``Path``'s test, not ``os.path.isabs``: on Windows a folder with a root
    # but no drive (``\Tools``) is on this process's current drive.
    return os.pathsep.join(folder for folder in folders if Path(folder).is_absolute())


def session_which(name: str) -> str | None:
    """``shutil.which(name)`` for the session running here: on its
    ``session_search_path()``, else the process's ``PATH``.
    """
    return which_on(name, session_search_path())


def which_on(name: str, search_path: str | None) -> str | None:
    """``shutil.which(name)`` on ``search_path`` alone; ``None``, the
    process's ``PATH``.

    Each folder is searched by its own path: given a bare name and ``path=``,
    ``shutil.which`` on Windows looks in this process's working folder first
    (``NeedCurrentDirectoryForExePath``), on a shared server another
    terminal's folder. A relative folder is skipped for the same reason.
    """
    if search_path is None:
        return shutil.which(name)
    for folder in search_path.split(os.pathsep):
        folder = folder.strip('"')
        if Path(folder).is_absolute() and (
            found := shutil.which(os.path.join(folder, name))
        ):
            return found
    return None


def session_variables() -> Mapping[str, str]:
    """The variables set for the session running here: its client's, else the
    process's own ``os.environ``.

    What a read of a variable on a session's behalf sees. Unlike
    ``session_environ()``, the base of a child process, it never holds what
    Vibe adds for children (a key setup holds or saved, the current ``.env``).
    """
    environment = current_session_environment()
    return os.environ if environment is None else environment.vars


def fallback_cwd() -> Path:
    """The folder to use where a request names none and no session gives one.

    On a shared server, the folder the client was started in, which it sent
    with its environment. Otherwise the process's own working directory, as in
    a private server. A session's own work runs in the session's folder, never
    this one.
    """
    environment = _session_environment.get()
    if environment is not None and environment.cwd is not None:
        return environment.cwd
    return Path.cwd()


def session_getenv(name: str, default: str | None = None) -> str | None:
    """``os.getenv`` for the session running here."""
    return session_variables().get(name, default)


def credential_variables(credentials: object) -> Mapping[str, str]:
    """The variables ``credentials`` reads its key from: those of the session
    it is bound to, else ``session_variables()``, as its resolution does.
    """
    environment = getattr(credentials, "session_environment", None)
    if isinstance(environment, SessionEnvironment):
        return environment.vars
    return session_variables()


__all__ = [
    "PRIVATE_VARIABLE_PREFIXES",
    "SessionEnvironment",
    "base_environ_for",
    "credential_variables",
    "current_session_environment",
    "environ_snapshot",
    "fallback_cwd",
    "is_private_variable",
    "is_process_wide_setting",
    "session_environ",
    "session_getenv",
    "session_search_path",
    "session_variables",
    "using_session_environment",
]
