from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import enum
from functools import lru_cache
import os
from pathlib import Path, PureWindowsPath
import platform
import shutil
import sys
import threading
from typing import Final, Literal

from vibe.utils.session_environment import (
    current_session_environment,
    fallback_cwd,
    session_search_path,
    which_on,
)

_GIT_EXECUTABLE_ENV: Final = "GIT_PYTHON_GIT_EXECUTABLE"
_GIT_IMPORT_LOCK: Final = threading.Lock()
_pinned_git_executable: str | None = None
# Each value ``git_python_import_environment`` wrote, and the one it hid. A
# reader on another thread must not take the import's executable, which may be
# a session's, for the process's override. Never cleared: a reader that saw the
# written value still finds it here after the import restored the variable.
_import_writes: dict[str, str | None] = {}
# The git each search found, by where it searched and the folders it refused:
# ``session_git_executable`` runs on every repository a session opens.
_SESSION_GIT_CACHE_SIZE: Final = 64
_session_git_lock: Final = threading.Lock()
_session_gits: dict[tuple[str, Path, Path | None], str] = {}

_PLATFORM_IDS: Final[dict[str, str]] = {
    "win32": "windows",
    "darwin": "darwin",
    "linux": "linux",
    "freebsd": "freebsd",
    "openbsd": "openbsd",
    "netbsd": "netbsd",
}

_PLATFORM_DISPLAY_NAMES: Final[dict[str, str]] = {
    "windows": "Windows",
    "darwin": "macOS",
    "linux": "Linux",
    "freebsd": "FreeBSD",
    "openbsd": "OpenBSD",
    "netbsd": "NetBSD",
}


def is_windows() -> bool:
    return sys.platform == "win32"


# The mode for directories only their user may open. On Windows, CPython turns
# mkdir(mode=0o700) into an ACL for the token's default owner, which is
# Administrators in an elevated process: the same user, unelevated, then cannot
# open the directory. Any other mode inherits the user profile's ACL, which is
# already private.
PRIVATE_DIRECTORY_MODE: Final = 0o777 if sys.platform == "win32" else 0o700


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and (is_windows() or os.access(path, os.X_OK))


def _resolved_executable(path: Path) -> Path | None:
    try:
        resolved = path.expanduser().resolve()
        return resolved if _is_executable_file(resolved) else None
    except (OSError, RuntimeError):
        return None


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def _is_overbroad_project_dir(directory: Path) -> bool:
    if directory.parent == directory:
        return True
    try:
        return directory == Path.home().expanduser().resolve()
    except (OSError, RuntimeError):
        return False


def _is_untrusted_project_executable(path: Path, project_dir: Path) -> bool:
    """Return whether automatic discovery must ignore a project-local binary.

    Filesystem roots and home directories also contain ordinary executable
    locations such as ``/usr/bin`` and ``~/.local/bin``. When either is the
    working directory, only a binary directly in that directory is treated as
    the implicit current-directory candidate.
    """
    if not _is_within(path, project_dir):
        return False
    if _is_overbroad_project_dir(project_dir):
        return path.parent == project_dir
    return True


def _executable_names(name: str) -> tuple[str, ...]:
    if not is_windows() or Path(name).suffix:
        return (name,)
    extensions = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
    return tuple(f"{name}{extension.lower()}" for extension in extensions if extension)


def _search_trusted_path(
    name: str, *, cwd: Path, search_path: str | None = None
) -> str | None:
    """Resolve an executable without Windows' implicit current-directory search.

    ``search_path``, a ``PATH`` value, is searched instead of the process's.
    A binary inside ``cwd`` is skipped, and so is one inside the folder the
    client of the session running here was started in: on a shared server,
    that client's project, whatever folder the lookup is for.
    """
    untrusted_dirs = _untrusted_dirs(cwd)
    for raw_entry in _path_entries(search_path):
        entry = Path(raw_entry.strip('"')).expanduser()
        if not entry.is_absolute():
            continue
        for executable_name in _executable_names(name):
            candidate = _resolved_executable(entry / executable_name)
            if candidate is not None and not any(
                _is_untrusted_project_executable(candidate, directory)
                for directory in untrusted_dirs
            ):
                return str(candidate)
    return None


def _untrusted_dirs(cwd: Path) -> tuple[Path, ...]:
    client_dir = _client_dir()
    if client_dir is None or client_dir == cwd:
        return (cwd,)
    return (cwd, client_dir)


def _client_dir() -> Path | None:
    """The folder the client of the session running here was started in,
    already resolved (``SessionEnvironment.from_client``); ``None`` without a
    session environment that names one.
    """
    environment = current_session_environment()
    return None if environment is None else environment.cwd


def _path_entries(search_path: str | None) -> list[str]:
    """The folders of ``search_path``; ``None``, the process's ``PATH``."""
    if search_path is None:
        return os.get_exec_path()
    return search_path.split(os.pathsep)


def _resolve_configured_git(configured: str) -> str | None:
    configured_path = Path(configured).expanduser()
    if not configured_path.is_absolute():
        return None
    resolved = _resolved_executable(configured_path)
    return str(resolved) if resolved is not None else None


def _find_standard_windows_git() -> str | None:
    for base in (
        os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("LOCALAPPDATA"),
    ):
        if not base:
            continue
        base_path = Path(base).expanduser()
        if not base_path.is_absolute():
            continue
        for relative in ("Git/cmd/git.exe", "Programs/Git/cmd/git.exe"):
            candidate = _resolved_executable(base_path / relative)
            # These roots come from the process environment, not the project,
            # and include Git for Windows' per-user LocalAppData install. Keep
            # that common installation working even when Vibe starts in the
            # user's home directory.
            if candidate is not None:
                return str(candidate)
    return None


def resolve_git_executable(
    *, cwd: Path | None = None, search_path: str | None = None
) -> str | None:
    """Return an absolute Git executable safe for application-owned calls.

    A process-level ``GIT_PYTHON_GIT_EXECUTABLE`` override is an explicit trust
    decision and may point at a portable installation. Automatic discovery never
    searches relative PATH entries or selects an executable from the project.
    ``search_path`` is searched instead of the process's ``PATH``.
    """
    configured = _configured_git()
    if configured:
        return _resolve_configured_git(configured)
    return _discover_git((cwd or fallback_cwd()).resolve(), search_path)


def _discover_git(project_dir: Path, search_path: str | None) -> str | None:
    """The trusted git ``search_path`` finds for work in ``project_dir``, then
    Git for Windows' standard folders; never the override.
    """
    if resolved := _search_trusted_path(
        "git", cwd=project_dir, search_path=search_path
    ):
        return resolved
    return _find_standard_windows_git() if is_windows() else None


def resolve_ssh_executable(*, cwd: Path | None = None) -> str | None:
    """Return an absolute SSH client that is not a project-local binary.

    Searched on the ``PATH`` of the session running here (its client's, on a
    shared server; the process's otherwise).
    Automatic discovery never searches relative PATH entries or selects an
    executable from the working directory, including Windows' implicit
    current-directory search used by ``shutil.which``.
    """
    return _search_trusted_path(
        "ssh", cwd=(cwd or fallback_cwd()).resolve(), search_path=session_search_path()
    )


def session_git_executable(*, cwd: Path | None = None) -> str | None:
    """The trusted git for work in ``cwd`` on behalf of the session running here.

    Found on that session's ``PATH``: its client's, on a shared server, and
    never the server process's, which is another terminal's; the process's
    without a session environment. A process-level ``GIT_PYTHON_GIT_EXECUTABLE``
    still wins for every session: the server's trust decision. Without one, the
    client's own value wins for its sessions: no more than its ``PATH`` decides.
    A git inside ``cwd`` or the client's folder is never chosen.

    A found git is kept until its file is gone: package managers such as
    Homebrew and Nix delete the versioned directory it points into on upgrade.
    """
    # Read once: the override never changes between this read and its use.
    configured = _configured_git() or _client_configured_git()
    if configured:
        return _resolve_configured_git(configured)
    search_path = session_search_path()
    project_dir = (cwd or fallback_cwd()).resolve()
    searched = os.pathsep.join(_path_entries(search_path))
    key = (searched, project_dir, _client_dir())
    with _session_git_lock:
        found = _session_gits.get(key)
    if found is not None and os.path.isfile(found):
        return found
    found = _discover_git(project_dir, search_path)
    with _session_git_lock:
        if found is None:
            _session_gits.pop(key, None)
        else:
            if len(_session_gits) >= _SESSION_GIT_CACHE_SIZE:
                _session_gits.clear()
            _session_gits[key] = found
    return found


def configure_git_python_executable(*, cwd: Path | None = None) -> str | None:
    """Return the trusted executable GitPython stays pinned to for the process.

    The pin is what GitPython imports with, and what the few GitPython paths
    that ignore a repository's own git use. A session's repositories run
    ``session_git_executable()`` instead.

    The pin is resolved again once its file is gone: package managers such as
    Homebrew and Nix delete the versioned directory it points into on upgrade.
    """
    global _pinned_git_executable
    configured = _configured_git()
    if configured:
        _pinned_git_executable = _resolve_configured_git(configured)
    elif _pinned_git_executable is None or not os.path.isfile(_pinned_git_executable):
        _pinned_git_executable = _discover_git((cwd or fallback_cwd()).resolve(), None)
    return _pinned_git_executable


@contextmanager
def git_python_import_environment(executable: str) -> Iterator[None]:
    """Expose the executable to GitPython's import-time refresh, not to children.

    The only process environment write left after start, once per process: a
    process that serves many connections imports GitPython before serving
    (``vibe.core.git.repo.import_git_python``), so no command a session starts
    meanwhile inherits it.
    """
    with _GIT_IMPORT_LOCK:
        if "git" in sys.modules:
            yield
            return
        previous = os.environ.get(_GIT_EXECUTABLE_ENV)
        # Recorded before the write: a reader never sees it unmasked.
        _import_writes.setdefault(executable, previous)
        os.environ[_GIT_EXECUTABLE_ENV] = executable
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(_GIT_EXECUTABLE_ENV, None)
            else:
                os.environ[_GIT_EXECUTABLE_ENV] = previous


def _configured_git() -> str | None:
    """The process's ``GIT_PYTHON_GIT_EXECUTABLE``, never the value GitPython's
    import holds there for a moment.
    """
    configured = os.environ.get(_GIT_EXECUTABLE_ENV)
    if configured is not None and configured in _import_writes:
        return _import_writes[configured]
    return configured


def _client_configured_git() -> str | None:
    """The ``GIT_PYTHON_GIT_EXECUTABLE`` the client of the session running here
    exported, if any. A shared server never has the process-level one: its
    launch drops it, so one terminal's git never wins for another's sessions.
    """
    environment = current_session_environment()
    return None if environment is None else environment.get(_GIT_EXECUTABLE_ENV)


def get_platform_id() -> str:
    """Canonical lowercase platform identifier (e.g. ``windows``, ``darwin``, ``linux``).

    Matches the values expected by ``ExperimentAttributes.os`` and is suitable for
    machine-readable contexts (telemetry, experiment targeting). Falls back to the
    raw ``sys.platform`` value for unknown platforms.
    """
    return _PLATFORM_IDS.get(sys.platform, sys.platform)


# Read from a file on macOS and Linux; the OS version does not change while the process runs.
@lru_cache(maxsize=1)
def get_platform_version() -> str | None:
    match get_platform_id():
        case "darwin":
            version = platform.mac_ver()[0] or platform.release()
        case "windows":
            version = platform.version() or platform.release()
        case "linux":
            version = _linux_os_version() or platform.release()
        case _:
            version = platform.release() or platform.version()
    return version or None


def _linux_os_version() -> str | None:
    try:
        os_release = platform.freedesktop_os_release()
    except OSError:
        return None
    return os_release.get("VERSION_ID") or os_release.get("VERSION")


def get_platform_display_name() -> str:
    """Human-readable platform name (e.g. ``Windows``, ``macOS``, ``Linux``).

    Suitable for surfacing in system prompts. Falls back to ``Unix-like`` for
    unknown platforms.
    """
    return _PLATFORM_DISPLAY_NAMES.get(get_platform_id(), "Unix-like")


class WindowsShellKind(enum.Enum):
    """Which shell the bash tool actually drives on Windows."""

    BASH = "bash"
    CMD = "cmd"


@dataclass(frozen=True)
class WindowsShell:
    """Resolved Windows shell shared by the executor and the system prompt.

    ``executable`` is the path to invoke for the resolved shell.
    """

    kind: WindowsShellKind
    executable: str | None


def _is_wsl_launcher(path: str) -> bool:
    """The WSL bash stubs forward into a Linux VM with its own
    filesystem, so it is not a drop-in shell for the current working directory.
    """
    norm = path.replace("\\", "/").lower()
    return (
        norm.endswith("/system32/bash.exe")
        or norm.endswith("/system32/bash")
        or norm.endswith("/microsoft/windowsapps/bash.exe")
        or norm.endswith("/microsoft/windowsapps/bash")
    )


def get_windows_bash_path() -> str | None:
    """Best-effort path to a usable ``bash.exe`` on Windows, or ``None``.

    Search order: the ``PATH`` of the session running here (its client's, on a
    shared server; the process's otherwise), scanning every entry, not just
    the first match; then a bash shipped alongside the ``git.exe`` that ``PATH``
    finds (Git for Windows); then common install locations. The WSL launcher
    at ``System32\\bash.exe`` is intentionally ignored — ``shutil.which``
    reports only the first hit, so a real Git Bash / MSYS2 bash listed after
    the WSL stub must still win.
    """
    return _windows_bash_path(session_search_path())


def _windows_bash_path(search_path: str | None, cwd: Path | None = None) -> str | None:
    if not is_windows():
        return None

    for path_entry in _path_entries(search_path):
        # A session's folder alone, never this process's working folder,
        # which ``shutil.which`` searches first on Windows.
        candidate = (
            shutil.which("bash", path=path_entry)
            if search_path is None
            else which_on("bash", path_entry)
        )
        if candidate and not _is_wsl_launcher(candidate):
            return candidate

    git = resolve_git_executable(cwd=cwd, search_path=search_path)
    if git:
        # Git for Windows layout: <git>\cmd\git.exe with bash under <git>\bin.
        git_root = Path(git).resolve().parent.parent
        for rel in ("bin/bash.exe", "usr/bin/bash.exe"):
            path = git_root / rel
            if path.is_file():
                return str(path)

    bases = [
        os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("LOCALAPPDATA"),
    ]
    for base in bases:
        if not base:
            continue
        for rel in ("Git/bin/bash.exe", "Programs/Git/bin/bash.exe"):
            path = Path(base) / rel
            if path.is_file():
                return str(path)

    return None


type CommandEnvironmentMode = Literal["unix", "git_bash", "powershell"]


def host_command_environment_mode() -> CommandEnvironmentMode:
    """The command environment mode a host Session picks on this platform."""
    if not is_windows():
        return "unix"
    if get_windows_bash_path() is not None:
        return "git_bash"
    return "powershell"


def _is_cmd_executable(path: str) -> bool:
    name = PureWindowsPath(path.strip('"')).name.lower()
    return name in {"cmd", "cmd.exe"}


def _get_windows_cmd_path() -> str:
    comspec = os.environ.get("COMSPEC")
    if comspec and _is_cmd_executable(comspec):
        return comspec

    system_root = os.environ.get("SystemRoot")
    if system_root:
        return str(PureWindowsPath(system_root.strip('"')) / "System32" / "cmd.exe")

    return "cmd.exe"


def resolve_windows_shell() -> WindowsShell:
    """Resolve the shell the bash tool will drive on Windows, for the session
    running here.

    An auto-detected bash is preferred, otherwise an explicit cmd.exe path. This
    is the single source of truth consumed by both the command executor and the
    system prompt so the two never disagree. Cached per ``PATH`` searched and
    working folder: each client of a shared server gets the shell its own
    ``PATH`` finds, and the Git Bash fallback never takes a git from the
    project it works in.
    """
    return resolve_windows_shell_on(session_search_path(), fallback_cwd().resolve())


@lru_cache(maxsize=32)
def resolve_windows_shell_on(search_path: str | None, cwd: Path) -> WindowsShell:
    """``resolve_windows_shell`` for ``search_path`` (``None``, the process's
    ``PATH``) and the working folder ``cwd``.
    """
    bash = _windows_bash_path(search_path, cwd)
    if bash:
        return WindowsShell(WindowsShellKind.BASH, bash)

    return WindowsShell(WindowsShellKind.CMD, _get_windows_cmd_path())
