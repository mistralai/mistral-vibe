"""Behavioral tests for the private stdlib-only POSIX output discard helper."""

from __future__ import annotations

from contextlib import suppress
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

import pytest

from tests.app_server._fd_leaks import assert_no_new_fds, snapshot_open_fds
from vibe.app_server._posix_output_discard import (
    FLAG,
    DiscardHandoffError,
    build_discard_command,
    launch_discard_helper,
)

_POSIX_ONLY = pytest.mark.skipif(
    os.name == "nt", reason="POSIX output discard helper requires POSIX"
)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_reaped(pid: int, *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not _pid_alive(pid)


def _wait_for_reaper_returncode(
    proc: subprocess.Popen[bytes], *, timeout: float = 3.0
) -> int | None:
    """Wait for the background reaper thread to populate ``proc.returncode`` without calling wait/poll."""
    deadline = time.monotonic() + timeout
    while proc.returncode is None and time.monotonic() < deadline:
        time.sleep(0.01)
    return proc.returncode


@_POSIX_ONLY
def test_drains_two_pipes_past_parent_exit_without_path_and_exits_on_eof(
    tmp_path: Path,
) -> None:
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    helper_pid: int | None = None
    with os.fdopen(out_w, "wb") as out_writer, os.fdopen(err_w, "wb") as err_writer:
        try:
            parent_script = (
                "import sys; "
                "from vibe.app_server._posix_output_discard import launch_discard_helper; "
                "res = launch_discard_helper([int(sys.argv[1]), int(sys.argv[2])]); "
                "print(res.pid, flush=True)"
            )
            env = {**os.environ, "PATH": ""}
            try:
                parent = subprocess.run(
                    [sys.executable, "-c", parent_script, str(out_r), str(err_r)],
                    pass_fds=(out_r, err_r),
                    env=env,
                    cwd=tmp_path,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=True,
                )
            finally:
                os.close(out_r)
                os.close(err_r)
            helper_pid = int(parent.stdout.strip())
            assert _pid_alive(helper_pid)
            chunk = b"x" * (256 * 1024)
            for writer in (out_writer, err_writer):
                for _ in range(16):
                    writer.write(chunk)
                writer.close()
            _wait_pid_reaped(helper_pid)
        finally:
            if helper_pid is not None and _pid_alive(helper_pid):
                with suppress(OSError):
                    os.kill(helper_pid, signal.SIGKILL)


@_POSIX_ONLY
def test_reaps_discard_helper_on_eof_while_parent_stays_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "")
    before_fds = snapshot_open_fds()
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    result = None
    try:
        with os.fdopen(out_w, "wb") as out_writer, os.fdopen(err_w, "wb") as err_writer:
            result = launch_discard_helper([out_r, err_r])
            out_writer.write(b"hello stdout\n")
            err_writer.write(b"hello stderr\n")
        _wait_pid_reaped(result.pid)
        assert _wait_for_reaper_returncode(result.process) == 0
    finally:
        if result is not None and _pid_alive(result.pid):
            with suppress(OSError):
                os.kill(result.pid, signal.SIGKILL)
    assert_no_new_fds(before_fds)


@_POSIX_ONLY
def test_logs_warning_when_discard_helper_exits_nonzero(
    caplog: pytest.LogCaptureFixture,
) -> None:
    before_fds = snapshot_open_fds()
    r_fd, w_fd = os.pipe()
    result = None
    try:
        with caplog.at_level(
            logging.WARNING, logger="vibe.app_server._posix_output_discard"
        ):
            result = launch_discard_helper(
                [r_fd],
                command_override=[
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    "raise SystemExit(3)",
                ],
            )
            assert _wait_for_reaper_returncode(result.process) == 3
            _wait_pid_reaped(result.pid)
            deadline = time.monotonic() + 3.0
            while (
                not any(
                    "exited with status 3" in rec.message
                    for rec in list(caplog.records)
                )
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
    finally:
        with suppress(OSError):
            os.close(w_fd)
        if result is not None and _pid_alive(result.pid):
            with suppress(OSError):
                os.kill(result.pid, signal.SIGKILL)
    assert any("exited with status 3" in rec.message for rec in caplog.records)
    assert_no_new_fds(before_fds)


@_POSIX_ONLY
def test_fails_without_leaking_fds_when_helper_spawn_fails() -> None:
    before_fds = snapshot_open_fds()
    r_fd, w_fd = os.pipe()
    try:
        with pytest.raises(DiscardHandoffError):
            launch_discard_helper(
                [r_fd], command_override=["/nonexistent/vibe-missing-discard-helper"]
            )
    finally:
        with suppress(OSError):
            os.close(w_fd)
    assert_no_new_fds(before_fds)


@_POSIX_ONLY
def test_hands_off_and_warns_without_leaking_fds_when_reaper_thread_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail_start(_self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    before_fds = snapshot_open_fds()
    r_fd, w_fd = os.pipe()
    result = None
    try:
        with caplog.at_level(
            logging.WARNING, logger="vibe.app_server._posix_output_discard"
        ):
            with os.fdopen(w_fd, "wb") as writer:
                result = launch_discard_helper([r_fd])
                writer.write(b"x" * (256 * 1024))
            assert result.process.wait(timeout=3.0) == 0
    finally:
        if result is not None and result.process.poll() is None:
            result.process.kill()
            result.process.wait(timeout=2.0)
    assert any("reaper thread" in rec.message for rec in caplog.records)
    assert_no_new_fds(before_fds)


@_POSIX_ONLY
def test_builds_commands_and_dispatches_app_server_entrypoint_flag() -> None:
    non_frozen = build_discard_command(
        [6, 7], executable="/usr/bin/python3", frozen=False
    )
    assert non_frozen[:3] == ["/usr/bin/python3", "-I", "-S"]
    assert non_frozen[3].endswith("_posix_output_discard.py")
    assert non_frozen[4:] == ["6", "7"]

    frozen = build_discard_command(
        [6, 7], executable="/bundle/vibe-app-server", frozen=True
    )
    assert frozen == ["/bundle/vibe-app-server", FLAG, "6", "7"]

    pipe_r, pipe_w = os.pipe()
    entrypoint_path = (
        Path(__file__).resolve().parents[2] / "vibe" / "app_server" / "entrypoint.py"
    )
    with os.fdopen(pipe_w, "wb") as pipe_writer:
        try:
            proc = subprocess.Popen(
                [sys.executable, str(entrypoint_path), FLAG, str(pipe_r)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(pipe_r,),
            )
        finally:
            os.close(pipe_r)
        try:
            pipe_writer.write(b"x" * (256 * 1024))
            pipe_writer.close()
            assert proc.wait(timeout=5.0) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
