"""The shared app server's restart out of its launcher's job on Windows, with
Windows' answers faked. The native checks are in ``test_shared_pipe_windows.py``.
"""

from __future__ import annotations

import os
import sys

import pytest

from vibe.app_server import _shared_restart, stdio
from vibe.app_server._shared_restart import (
    EXIT_STILL_IN_JOB,
    RESTARTED_ENV,
    VENV_LAUNCHER_ENV,
    Restart,
    is_restarted,
    restart_command,
    restart_note,
    restart_out_of_launcher_job,
    should_restart,
)
from vibe.app_server._shared_server import is_private_variable
from vibe.app_server._win_security import JobState

_PID = 4242
_FIRST_PID = 31


def _launcher_job(pid: int = _PID) -> JobState:
    return JobState(
        kills_on_close=True, silent_breakaway=True, process_count=1, process_ids=(pid,)
    )


@pytest.fixture(autouse=True)
def _no_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_shared_restart, "_note", None)
    monkeypatch.delenv(RESTARTED_ENV, raising=False)


@pytest.mark.parametrize(
    ("job", "restarts"),
    [
        (_launcher_job(), True),
        (None, False),
        # A job that does not end it with the launcher ends nothing.
        (JobState(False, True, 1, (_PID,)), False),
        # A terminal's job: the start refusal's business, not a launcher's.
        (JobState(True, False, 1, (_PID,)), False),
        (JobState(True, True, 2, (_PID, 7)), False),
    ],
)
def test_only_a_launchers_job_that_ends_it_restarts_it(
    job: JobState | None, restarts: bool
) -> None:
    assert should_restart(job, _PID) is restarts


@pytest.mark.parametrize(
    ("environ", "restarted"),
    [
        ({RESTARTED_ENV: str(_FIRST_PID)}, True),
        ({}, False),
        # Set from outside, or left by another process: not its parent.
        ({RESTARTED_ENV: "1"}, False),
        ({RESTARTED_ENV: str(_PID)}, False),
    ],
)
def test_only_a_marker_naming_its_parent_makes_it_the_restarted_server(
    environ: dict[str, str], restarted: bool
) -> None:
    assert is_restarted(environ, _FIRST_PID) is restarted


def test_the_restart_runs_the_same_command_on_the_base_interpreter_in_the_venv() -> (
    None
):
    restart = restart_command(
        base_executable=r"C:\Python312\python.exe",
        executable=r"C:\project\.venv\Scripts\python.exe",
        orig_argv=[r"C:\project\.venv\Scripts\python.exe", "-m", "app", "--shared"],
        environ={"VIBE_HOME": r"C:\home"},
        first_pid=_PID,
    )

    assert restart.argv == [r"C:\Python312\python.exe", "-m", "app", "--shared"]
    assert restart.env == {
        "VIBE_HOME": r"C:\home",
        RESTARTED_ENV: str(_PID),
        VENV_LAUNCHER_ENV: r"C:\project\.venv\Scripts\python.exe",
    }


def test_outside_a_venv_the_restart_names_no_venv() -> None:
    restart = restart_command(
        base_executable=r"C:\Python312\python.exe",
        executable=r"c:\python312\PYTHON.EXE",
        orig_argv=["python", "server.py"],
        environ={},
        first_pid=_PID,
    )

    assert restart.env == {RESTARTED_ENV: str(_PID)}


def test_the_marker_is_private_so_no_process_the_server_starts_inherits_it() -> None:
    assert is_private_variable(RESTARTED_ENV)


class _Starts:
    def __init__(self, exit_code: int = 0, error: OSError | None = None) -> None:
        self.restarts: list[Restart] = []
        self.exit_code = exit_code
        self.error = error

    def __call__(self, restart: Restart) -> _Starts:
        if self.error is not None:
            raise self.error
        self.restarts.append(restart)
        return self

    def wait(self) -> int:
        return self.exit_code


def _restart(starts: _Starts, job: JobState | None) -> int | None:
    def read_job() -> JobState | None:
        return job

    return restart_out_of_launcher_job(windows=True, read_job=read_job, start=starts)


def test_from_a_launchers_job_it_waits_for_the_new_server_and_exits_with_its_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "getpid", lambda: _PID)
    starts = _Starts(exit_code=78)

    assert _restart(starts, _launcher_job()) == 78
    [restart] = starts.restarts
    assert restart.env[RESTARTED_ENV] == str(_PID)
    assert restart.argv[1:] == sys.orig_argv[1:]


def test_a_stray_marker_neither_stops_the_restart_nor_reaches_the_new_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(RESTARTED_ENV, "1")
    monkeypatch.setattr(os, "getpid", lambda: _PID)
    monkeypatch.setattr(os, "getppid", lambda: _FIRST_PID)
    starts = _Starts(exit_code=0)

    assert _restart(starts, _launcher_job()) == 0
    [restart] = starts.restarts
    assert restart.env[RESTARTED_ENV] == str(_PID)


def test_a_restart_that_cannot_start_leaves_this_process_to_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "getpid", lambda: _PID)

    assert _restart(_Starts(error=PermissionError("denied")), _launcher_job()) is None
    note = restart_note()
    assert note is not None
    assert note.startswith("could not restart out of its launcher's job (denied)")


def test_a_new_server_still_in_a_job_leaves_the_first_one_to_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "getpid", lambda: _PID)

    assert _restart(_Starts(exit_code=EXIT_STILL_IN_JOB), _launcher_job()) is None
    note = restart_note()
    assert note is not None
    assert "still in a job" in note


def test_the_new_server_out_of_every_job_serves_and_says_where_it_came_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(RESTARTED_ENV, str(_FIRST_PID))
    monkeypatch.setenv(VENV_LAUNCHER_ENV, r"C:\venv\Scripts\python.exe")
    monkeypatch.setattr(os, "getppid", lambda: _FIRST_PID)
    starts = _Starts()

    assert _restart(starts, None) is None
    assert restart_note() == (
        f"restarted out of its launcher's job by process {_FIRST_PID}"
    )
    assert starts.restarts == []
    # Read at start: a Python a session starts must not take this venv.
    assert VENV_LAUNCHER_ENV not in os.environ


def test_the_new_server_still_in_a_job_exits_before_anything_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(RESTARTED_ENV, str(_FIRST_PID))
    monkeypatch.setattr(os, "getppid", lambda: _FIRST_PID)

    assert _restart(_Starts(), JobState(True, False, 3, ())) == EXIT_STILL_IN_JOB


@pytest.mark.parametrize("job", [None, JobState(True, False, 1, (_PID,))])
def test_no_launchers_job_no_restart(
    job: JobState | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "getpid", lambda: _PID)
    starts = _Starts()

    assert _restart(starts, job) is None
    assert starts.restarts == []
    assert restart_note() is None


def test_off_windows_nothing_restarts() -> None:
    starts = _Starts()

    assert restart_out_of_launcher_job(windows=False, start=starts) is None
    assert starts.restarts == []


def _no_access() -> JobState | None:
    raise OSError("no access")


def test_a_job_that_cannot_be_read_leaves_the_start_refusal_to_say_why() -> None:
    starts = _Starts()

    assert (
        restart_out_of_launcher_job(windows=True, read_job=_no_access, start=starts)
        is None
    )
    assert starts.restarts == []


def test_a_new_server_that_cannot_read_its_job_leaves_the_first_one_to_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(RESTARTED_ENV, str(_FIRST_PID))
    monkeypatch.setenv(VENV_LAUNCHER_ENV, r"C:\venv\Scripts\python.exe")
    monkeypatch.setattr(os, "getppid", lambda: _FIRST_PID)

    assert (
        restart_out_of_launcher_job(windows=True, read_job=_no_access, start=_Starts())
        == EXIT_STILL_IN_JOB
    )
    assert VENV_LAUNCHER_ENV not in os.environ


def test_the_shared_server_exits_with_the_restarted_servers_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["vibe-app-server", "--shared", "--build", "b", "--run-dir", "r"]
    )
    monkeypatch.setattr(_shared_restart, "restart_out_of_launcher_job", lambda: 75)

    with pytest.raises(SystemExit) as exited:
        stdio.main()

    assert exited.value.code == 75
