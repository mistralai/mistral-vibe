r"""On Windows, the shared app server restarts out of its launcher's job (VIBE-6813).

A launcher (uv's trampoline, a venv's ``python.exe``) puts the server in a
job that ends every process in it, and in the jobs nested in it, once the
launcher exits. The server's own job (``_shared_pipe``, access check 2) would
be nested in it, so a process a session leaves running (a dev server, a
watcher) would stop with the server.

So, first thing, a server whose job is a launcher's starts itself again on
``sys._base_executable`` with the same arguments and environment, as
``multiprocessing`` does. That job lets its processes' children leave it
(``JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK``), and the CLI starts the launcher
in no job, so the new process is in none: the job it then makes is its own.
It runs every step of a server's start as before: start refusals, election,
publication, its stderr log.

The first process does not serve. It waits for the new one for its whole
life and exits with its exit code, so the process the CLI started lives as
long as the server and exits with the server's code (75, 78, ...), as
before. A marker variable, the first process's pid, keeps the new process
from restarting again; it counts only in that process's child, so a stray
one in the environment changes nothing.

When the restart cannot start, or the new process is still in a job (one
further out that refused to let it go, which the CLI never starts the
launcher in), the first process serves itself, in the launcher's job, as
before this change. The new process tells that by exiting with
:data:`EXIT_STILL_IN_JOB` before it does anything else.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import ntpath
import os
import signal
import subprocess
import sys
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from vibe.app_server._win_security import JobState

# Private (``VIBE_SHARED_``): the server removes it with the others, so no
# process it starts inherits it. Holds the first process's pid.
RESTARTED_ENV: Final = "VIBE_SHARED_APP_SERVER_RESTARTED"
# As ``multiprocessing`` sets it: the base interpreter then takes the venv's
# ``sys.executable`` and site-packages.
VENV_LAUNCHER_ENV: Final = "__PYVENV_LAUNCHER__"
# Only between the two processes: the first then serves itself, so the CLI
# never sees it.
EXIT_STILL_IN_JOB: Final = 77
_CREATE_NEW_PROCESS_GROUP: Final = 0x00000200
_CREATE_NO_WINDOW: Final = 0x08000000

# What the server writes in its stderr log once it has one
# (``_shared_pipe.detach_windows``).
_note: str | None = None


def restart_note() -> str | None:
    """What :func:`restart_out_of_launcher_job` did, for the stderr log."""
    return _note


def is_restarted(environ: Mapping[str, str], parent_pid: int) -> bool:
    """Whether this process is the restarted one: the marker names its parent."""
    return environ.get(RESTARTED_ENV) == str(parent_pid)


def should_restart(job: JobState | None, pid: int) -> bool:
    """Whether process ``pid``, in ``job``, starts itself again: only from a
    launcher's job that ends its processes when it closes.
    """
    from vibe.app_server._win_security import launcher_job

    if job is None:
        return False
    return job.kills_on_close and launcher_job(job, pid)


@dataclass(frozen=True, slots=True)
class Restart:
    argv: list[str]
    env: dict[str, str]


def restart_command(
    *,
    base_executable: str,
    executable: str,
    orig_argv: Sequence[str],
    environ: Mapping[str, str],
    first_pid: int,
) -> Restart:
    """The same command line on the base interpreter, with the marker naming
    ``first_pid``; in a venv, with the variable that makes the base
    interpreter take the venv.
    """
    env = dict(environ)
    env[RESTARTED_ENV] = str(first_pid)
    # Windows paths: case-insensitive, either slash.
    if ntpath.normcase(executable) != ntpath.normcase(base_executable):
        env[VENV_LAUNCHER_ENV] = executable
    return Restart([base_executable, *orig_argv[1:]], env)


class _Started(Protocol):
    def wait(self) -> int: ...


def _read_job() -> JobState | None:
    from vibe.app_server._win_security import own_job

    return own_job()


def _start(restart: Restart) -> _Started:
    return subprocess.Popen(
        restart.argv,
        env=restart.env,
        stdin=subprocess.DEVNULL,
        creationflags=_CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP,
    )


def restart_out_of_launcher_job(
    *,
    windows: bool = sys.platform == "win32",
    read_job: Callable[[], JobState | None] = _read_job,
    start: Callable[[Restart], _Started] = _start,
) -> int | None:
    """On Windows, from a launcher's job: start this server again out of it,
    wait for it, and return its exit code to exit with. None when this
    process serves: not Windows, no such job, restarted already and out of
    every job, or the restart failed. :data:`EXIT_STILL_IN_JOB` for a
    restarted process still in a job, or that cannot read its job, which
    must exit with it at once.
    """
    if not windows:
        return None
    restarted = is_restarted(os.environ, os.getppid())
    if restarted:
        # Read at start only: no Python a session starts may take this venv.
        os.environ.pop(VENV_LAUNCHER_ENV, None)
    try:
        job = read_job()
    except OSError:
        # The first process serves, whose start refusal reads it again and
        # says why.
        return EXIT_STILL_IN_JOB if restarted else None
    if restarted:
        return _as_restarted(job)
    if not should_restart(job, os.getpid()):
        return None
    return _restart_and_wait(start)


def _as_restarted(job: JobState | None) -> int | None:
    global _note
    if job is not None:
        # Before anything else: the first process serves instead.
        return EXIT_STILL_IN_JOB
    _note = f"restarted out of its launcher's job by process {os.getppid()}"
    return None


def _restart_and_wait(start: Callable[[Restart], _Started]) -> int | None:
    global _note
    restart = restart_command(
        base_executable=getattr(sys, "_base_executable", sys.executable),
        executable=sys.executable,
        orig_argv=sys.orig_argv,
        environ=os.environ,
        first_pid=os.getpid(),
    )
    try:
        child = start(restart)
    except OSError as e:
        _note = (
            f"could not restart out of its launcher's job ({e}): processes its "
            "sessions leave running stop with it"
        )
        return None
    # As the server: console events do nothing (``_shared_pipe``).
    for name in ("SIGINT", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, signal.SIG_IGN)
    exit_code = child.wait()
    if exit_code == EXIT_STILL_IN_JOB:
        _note = (
            "could not restart out of its launcher's job (the new process was "
            "still in a job): processes its sessions leave running stop with it"
        )
        return None
    return exit_code


__all__ = [
    "EXIT_STILL_IN_JOB",
    "RESTARTED_ENV",
    "VENV_LAUNCHER_ENV",
    "Restart",
    "is_restarted",
    "restart_command",
    "restart_note",
    "restart_out_of_launcher_job",
    "should_restart",
]
