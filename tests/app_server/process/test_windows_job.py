"""Behavior tests for private Windows Job Object subprocess primitives."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import ctypes
import logging
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, cast

import pytest

from vibe.app_server._process import _windows_job
from vibe.app_server._process._windows_job import (
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    CREATE_SUSPENDED,
    WindowsJob,
    create_windows_job,
    resume_primary_thread,
    retry_job_op,
)


class _WinOSError(OSError):
    def __init__(self, message: str, winerror: int) -> None:
        super().__init__(message)
        self.winerror = winerror


@pytest.mark.parametrize(
    ("fail_count", "winerror", "expected_ok", "expected_attempts"),
    [(1, None, True, 2), (5, None, False, 2), (5, 6, False, 1)],
    ids=("transient", "bounded", "invalid-handle"),
)
def test_retry_job_op_retry_bounds(
    caplog: pytest.LogCaptureFixture,
    fail_count: int,
    winerror: int | None,
    expected_ok: bool,
    expected_attempts: int,
) -> None:
    attempts = 0

    def op() -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= fail_count:
            if winerror is not None:
                raise _WinOSError("handle error", winerror)
            raise OSError("handle error")

    with caplog.at_level(logging.WARNING, logger=_windows_job.__name__):
        assert retry_job_op(op, action="close Job handle") is expected_ok
    assert attempts == expected_attempts
    assert ("Failed to close Job handle" in caplog.text) is (not expected_ok)


def test_retry_job_op_does_not_mask_primary_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ok = True
    with caplog.at_level(logging.WARNING, logger=_windows_job.__name__):
        with pytest.raises(RuntimeError, match="primary failure"):
            try:
                raise RuntimeError("primary failure")
            finally:
                ok = retry_job_op(
                    lambda: (_ for _ in ()).throw(OSError("close failed")),
                    action="close Job handle",
                )
    assert ok is False
    assert "Failed to close Job handle" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="Non-Windows guard test")
def test_non_windows_helpers_raise_oserror() -> None:
    with pytest.raises(OSError, match="only available on Windows"):
        create_windows_job()
    with pytest.raises(OSError, match="only available on Windows"):
        resume_primary_thread(1234)


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _wait_for_pid(path: Path, *, timeout: float = 5.0) -> int:
    pid_text = ""

    def ready() -> bool:
        nonlocal pid_text
        if path.is_file():
            pid_text = path.read_text(encoding="utf-8").strip()
            return bool(pid_text)
        return False

    if not _wait_until(ready, timeout=timeout):
        raise AssertionError(f"Timed out waiting for {path}")
    return int(pid_text)


class _WindowsProcessHandle:
    """Retained Win32 process handle that raises on query/wait API failures."""

    _ACCESS = 0x00100000 | 0x1000 | 0x1  # SYNCHRONIZE | QUERY_LIMITED_INFO | TERMINATE

    def __init__(self, handle: int, kernel32: Any) -> None:
        self._handle: int | None = handle
        self._k32 = kernel32

    @staticmethod
    def _win_error() -> OSError:
        win = cast(Any, ctypes)
        return cast(OSError, win.WinError(win.get_last_error()))

    @classmethod
    def open(cls, pid: int) -> _WindowsProcessHandle:
        k32 = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
        u32, ptr, c_int = ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int
        for name, args, res in (
            ("OpenProcess", [u32, c_int, u32], ptr),
            ("WaitForSingleObject", [ptr, u32], u32),
            ("GetExitCodeProcess", [ptr, ctypes.POINTER(u32)], c_int),
            ("TerminateProcess", [ptr, u32], c_int),
            ("CloseHandle", [ptr], c_int),
        ):
            fn = getattr(k32, name)
            fn.argtypes, fn.restype = args, res
        handle = k32.OpenProcess(cls._ACCESS, 0, pid)
        if not handle:
            raise cls._win_error()
        return cls(int(handle), k32)

    def wait_exited(self, timeout_ms: int) -> bool:
        if self._handle is None:
            raise OSError("process handle already closed")
        status = int(self._k32.WaitForSingleObject(self._handle, timeout_ms))
        if status == 0:
            return True
        if status == 0x102:
            return False
        raise self._win_error()

    def is_alive(self) -> bool:
        if self._handle is None:
            raise OSError("process handle already closed")
        code = ctypes.c_uint32(0)
        if not self._k32.GetExitCodeProcess(self._handle, ctypes.byref(code)):
            raise self._win_error()
        return code.value == 259

    def terminate_and_close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        try:
            if self.is_alive():
                self._k32.TerminateProcess(handle, 1)
                self._k32.WaitForSingleObject(handle, 2000)
        finally:
            self._handle = None
            self._k32.CloseHandle(handle)


@contextmanager
def _managed_job_tree(
    tmp_path: Path, *, parent_exit_code: int | None = None
) -> Iterator[tuple[subprocess.Popen[bytes], WindowsJob, _WindowsProcessHandle]]:
    child_pid_file = tmp_path / "child.pid"
    child_script, parent_script = tmp_path / "child.py", tmp_path / "parent.py"
    child_script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    tail = (
        f"sys.exit({parent_exit_code})\n"
        if parent_exit_code is not None
        else "time.sleep(30)\n"
    )
    parent_script.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"c = subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid))\n{tail}",
        encoding="utf-8",
    )
    job = create_windows_job()
    proc: subprocess.Popen[bytes] | None = None
    child_handle: _WindowsProcessHandle | None = None
    try:
        proc = subprocess.Popen(
            [sys.executable, str(parent_script)],
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            creationflags=CREATE_NEW_PROCESS_GROUP
            | CREATE_SUSPENDED
            | CREATE_NO_WINDOW,
        )
        job.assign(proc.pid)
        resume_primary_thread(proc.pid)
        child_handle = _WindowsProcessHandle.open(_wait_for_pid(child_pid_file))
        assert child_handle.is_alive() is True
        yield proc, job, child_handle
    finally:
        retry_job_op(job.close, action="close test Job Object")
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
        if child_handle is not None:
            child_handle.terminate_and_close()


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Job Object test")
def test_windows_native_job_terminate_stops_descendant_tree(tmp_path: Path) -> None:
    """Native Windows proof: terminate() stops descendants before handle closure."""
    with _managed_job_tree(tmp_path) as (proc, job, child_handle):
        assert job.active_processes() >= 2
        job.terminate()
        proc.wait(timeout=2.0)
        assert _wait_until(lambda: job.active_processes() == 0, timeout=2.0) is True
        assert child_handle.wait_exited(500) is True
        assert child_handle.is_alive() is False


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Job Object test")
def test_windows_native_job_close_stops_descendant_tree(tmp_path: Path) -> None:
    """Native Windows proof: KILL_ON_JOB_CLOSE stops descendants on close alone."""
    with _managed_job_tree(tmp_path) as (proc, job, child_handle):
        assert job.active_processes() >= 2
        job.close()
        assert child_handle.wait_exited(2000) is True
        assert child_handle.is_alive() is False
        proc.wait(timeout=2.0)


@pytest.mark.parametrize("exit_code", [0, 7])
@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Job Object test")
def test_windows_native_job_clear_kill_on_close_preserves_detached_child(
    tmp_path: Path, exit_code: int
) -> None:
    """Native Windows proof: clearing KILL_ON_JOB_CLOSE preserves detached helpers."""
    with _managed_job_tree(tmp_path, parent_exit_code=exit_code) as (
        proc,
        job,
        child_handle,
    ):
        assert proc.wait(timeout=2.0) == exit_code
        assert job.active_processes() >= 1
        job.clear_kill_on_close()
        job.close()
        assert child_handle.wait_exited(2000) is False
        assert child_handle.is_alive() is True
