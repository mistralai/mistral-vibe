"""Behavior tests for the private Windows Job asyncio subprocess wrapper."""

from __future__ import annotations

import asyncio
import asyncio.base_subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
import ctypes
import logging
from pathlib import Path
import subprocess
import sys
import time
from types import MappingProxyType
from typing import Any, cast

import pytest

from vibe.app_server._process import _windows_job, _windows_job_process
from vibe.app_server._process._windows_job import (
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    CREATE_SUSPENDED,
    WindowsJob,
    resume_primary_thread,
)
from vibe.app_server._process._windows_job_process import spawn_in_windows_job


class _FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.killed = False
        self._done = asyncio.Event()

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode if self.returncode is not None else 1

    def kill(self) -> None:
        self.killed = True
        self.finish(1)

    def finish(self, code: int) -> None:
        self.returncode = code
        self._done.set()


class _FakeJob:
    def __init__(
        self,
        events: list[str],
        *,
        active_sequence: tuple[int, ...] = (0,),
        fail_assign: bool = False,
        fail_active: bool = False,
        fail_clear_attempts: int = 0,
        fail_terminate: bool = False,
        fail_close_attempts: int = 0,
        on_terminate: Callable[[], None] | None = None,
    ) -> None:
        self._events = events
        self._active = list(active_sequence)
        self._fail_assign = fail_assign
        self._fail_active = fail_active
        self._fail_clear_attempts = fail_clear_attempts
        self._fail_terminate = fail_terminate
        self._fail_close_attempts = fail_close_attempts
        self._on_terminate = on_terminate
        self.clear_attempts = self.close_attempts = 0
        self.cleared = self.closed = False

    def assign(self, process_id: int) -> None:
        if self._fail_assign:
            raise OSError(f"cannot assign {process_id}")
        self._events.append(f"assign:{process_id}")

    def active_processes(self) -> int:
        if self._fail_active:
            raise OSError("cannot query job accounting")
        return self._active.pop(0) if len(self._active) > 1 else self._active[0]

    def clear_kill_on_close(self) -> None:
        self.clear_attempts += 1
        self._events.append("clear_kill_on_close")
        if self.clear_attempts <= self._fail_clear_attempts:
            raise OSError("clear kill-on-close failed")
        self.cleared = True

    def terminate(self) -> None:
        if self._fail_terminate:
            raise OSError("cannot terminate job")
        self._events.append("terminate")
        if self._on_terminate is not None:
            self._on_terminate()

    def close(self) -> None:
        self.close_attempts += 1
        self._events.append("close")
        if self.close_attempts <= self._fail_close_attempts:
            raise OSError("close handle failed")
        self.closed = True


def _patch_spawn(
    monkeypatch: pytest.MonkeyPatch,
    fake_proc: _FakeProcess,
    fake_job: _FakeJob,
    events: list[str],
    *,
    captured_flags: list[int] | None = None,
    captured_env: list[object] | None = None,
    fail_resume: bool = False,
) -> None:
    async def fake_exec(*_argv: object, **kwargs: Any) -> asyncio.subprocess.Process:
        if captured_flags is not None:
            captured_flags.append(kwargs["creationflags"])
        if captured_env is not None:
            captured_env.append(kwargs.get("env"))
        events.append("spawn")
        return cast(asyncio.subprocess.Process, fake_proc)

    def fake_resume(pid: int) -> None:
        if fail_resume:
            raise OSError(f"cannot resume {pid}")
        events.append(f"resume:{pid}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(_windows_job_process, "create_windows_job", lambda: fake_job)
    monkeypatch.setattr(_windows_job_process, "resume_primary_thread", fake_resume)


@pytest.mark.asyncio
async def test_spawn_assigns_suspended_process_before_resume_and_waits_for_job_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    captured_flags: list[int] = []
    fake_proc = _FakeProcess(pid=4242)
    fake_job = _FakeJob(events, active_sequence=(1, 1, 0))
    _patch_spawn(
        monkeypatch, fake_proc, fake_job, events, captured_flags=captured_flags
    )

    managed = await spawn_in_windows_job(
        ["pwsh.exe", "-Command", "Start-Sleep 30"], cwd=tmp_path
    )
    assert managed.pid == 4242 and managed.returncode is None
    fake_proc.finish(0)
    assert await managed.wait() == 0
    assert await managed.terminate(timeout_seconds=1.0) is True
    assert managed.close() is True

    assert captured_flags == [
        CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED | CREATE_NO_WINDOW
    ]
    assert events == ["spawn", "assign:4242", "resume:4242", "terminate", "close"]
    assert fake_job.active_processes() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail_assign", "fail_resume", "pattern"),
    [(True, False, "cannot assign 5151"), (False, True, "cannot resume 5151")],
)
async def test_spawn_kills_suspended_child_and_closes_job_on_setup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_assign: bool,
    fail_resume: bool,
    pattern: str,
) -> None:
    events: list[str] = []
    fake_proc = _FakeProcess(pid=5151)
    fake_job = _FakeJob(events, fail_assign=fail_assign)
    _patch_spawn(monkeypatch, fake_proc, fake_job, events, fail_resume=fail_resume)

    with pytest.raises(OSError, match=pattern):
        await spawn_in_windows_job(["pwsh.exe", "-Command", "echo hi"], cwd=tmp_path)

    assert fake_proc.killed is True
    assert fake_job.closed is True
    assert "resume:5151" not in events


@pytest.mark.asyncio
async def test_spawn_closes_job_if_exec_raises_file_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_job = _FakeJob([])

    async def missing_exec(
        *_argv: object, **_kwargs: Any
    ) -> asyncio.subprocess.Process:
        raise FileNotFoundError("shell not found")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing_exec)
    monkeypatch.setattr(_windows_job_process, "create_windows_job", lambda: fake_job)

    with pytest.raises(FileNotFoundError, match="shell not found"):
        await spawn_in_windows_job(["missing.exe"], cwd=tmp_path)

    assert fake_job.closed is True


@pytest.mark.asyncio
async def test_terminate_falls_back_to_process_kill_and_bounds_stuck_descendant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    fake_proc = _FakeProcess(pid=6262)
    fake_job = _FakeJob(events, active_sequence=(1,), fail_terminate=True)
    _patch_spawn(monkeypatch, fake_proc, fake_job, events)

    managed = await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path)
    emptied = await managed.terminate(timeout_seconds=0.05)
    assert managed.close() is True

    assert fake_proc.killed is True
    assert emptied is False
    assert fake_job.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_terminate", [False, True])
async def test_terminate_reports_unconfirmed_when_job_query_raises_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_terminate: bool
) -> None:
    events: list[str] = []
    fake_proc = _FakeProcess(pid=7373)
    fake_job = _FakeJob(events, fail_active=True, fail_terminate=fail_terminate)
    _patch_spawn(monkeypatch, fake_proc, fake_job, events)

    managed = await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path)
    if not fail_terminate:
        fake_proc.finish(1)
    emptied = await managed.terminate(timeout_seconds=0.05)
    assert managed.close() is True

    assert fake_proc.returncode == 1
    assert emptied is False
    assert fake_job.closed is True


@pytest.mark.asyncio
async def test_release_on_exit_clears_kill_on_close_with_bounded_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    fake_proc = _FakeProcess(pid=8080)
    fake_job = _FakeJob(events, fail_clear_attempts=1, fail_close_attempts=1)
    _patch_spawn(monkeypatch, fake_proc, fake_job, events)

    managed = await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path)
    assert managed.release_on_exit() is True
    assert fake_job.clear_attempts == 2 and fake_job.close_attempts == 2
    assert fake_job.cleared is True and fake_job.closed is True
    assert events[-4:] == [
        "clear_kill_on_close",
        "clear_kill_on_close",
        "close",
        "close",
    ]


@pytest.mark.asyncio
async def test_release_on_exit_surfaces_clear_failure_without_masking_and_still_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    fake_proc = _FakeProcess(pid=8181)
    fake_job = _FakeJob(events, fail_clear_attempts=5)
    _patch_spawn(monkeypatch, fake_proc, fake_job, events)

    managed = await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path)
    with caplog.at_level(logging.WARNING, logger=_windows_job.__name__):
        released = managed.release_on_exit()

    assert released is False
    assert fake_job.clear_attempts == 2 and fake_job.cleared is False
    assert fake_job.closed is True
    assert "Failed to clear KILL_ON_JOB_CLOSE" in caplog.text


@pytest.mark.asyncio
async def test_close_retries_boundedly_without_masking_and_allows_later_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    fake_proc = _FakeProcess(pid=8484)
    fake_job = _FakeJob(events, fail_close_attempts=2)
    _patch_spawn(monkeypatch, fake_proc, fake_job, events)

    managed = await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path)
    closed_first = True
    with caplog.at_level(logging.WARNING, logger=_windows_job.__name__):
        with pytest.raises(RuntimeError, match="primary failure"):
            try:
                raise RuntimeError("primary failure")
            finally:
                closed_first = managed.close()

    assert closed_first is False and fake_job.close_attempts == 2
    assert fake_job.closed is False
    assert "Failed to close Windows Job Object handle" in caplog.text
    assert managed.close() is True and fake_job.close_attempts == 3
    assert fake_job.closed is True


@pytest.mark.asyncio
async def test_waits_for_live_leader_exit_and_empty_job_when_terminated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    loop = asyncio.get_running_loop()
    fake_proc = _FakeProcess(pid=8585)

    def schedule_finish() -> None:
        loop.call_later(0.01, fake_proc.finish, 1)

    fake_job = _FakeJob(events, active_sequence=(1, 0), on_terminate=schedule_finish)
    _patch_spawn(monkeypatch, fake_proc, fake_job, events)

    managed = await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path)
    emptied = await managed.terminate(timeout_seconds=1.0)

    assert emptied is True
    assert managed.returncode == 1
    assert fake_job.active_processes() == 0
    assert managed.close() is True


@pytest.mark.asyncio
async def test_returns_false_when_live_leader_exceeds_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    now = 100.0
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    fake_proc = _FakeProcess(pid=8686)
    fake_job = _FakeJob(events, active_sequence=(1,))
    _patch_spawn(monkeypatch, fake_proc, fake_job, events)
    monkeypatch.setattr(_windows_job_process, "_monotonic", lambda: now)
    monkeypatch.setattr(_windows_job_process, "_sleep", fake_sleep)

    managed = await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path)
    emptied = await managed.terminate(timeout_seconds=0.05)

    assert emptied is False
    assert managed.returncode is None
    assert sum(sleeps) == pytest.approx(0.05)
    assert all(
        0.0 < delay <= _windows_job_process._POLL_INTERVAL_SECONDS for delay in sleeps
    )
    assert managed.close() is True


@pytest.mark.asyncio
async def test_propagates_cancellation_when_cancelled_while_waiting_on_live_leader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    terminated = asyncio.Event()
    fake_proc = _FakeProcess(pid=8787)
    fake_job = _FakeJob(events, active_sequence=(1,), on_terminate=terminated.set)
    _patch_spawn(monkeypatch, fake_proc, fake_job, events)

    managed = await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path)
    terminate_task = asyncio.create_task(managed.terminate(timeout_seconds=1.0))
    await asyncio.wait_for(terminated.wait(), timeout=1.0)
    terminate_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await terminate_task

    assert managed.returncode is None
    assert managed.close() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("leader_exits_during_cleanup", [True, False])
async def test_completes_terminate_after_caller_already_caught_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leader_exits_during_cleanup: bool
) -> None:
    events: list[str] = []
    loop = asyncio.get_running_loop()
    prior_cancel_ready = asyncio.Event()
    fake_proc = _FakeProcess(pid=8888)

    def schedule_finish() -> None:
        loop.call_later(0.01, fake_proc.finish, 1)

    fake_job = _FakeJob(
        events,
        active_sequence=(1, 0) if leader_exits_during_cleanup else (1,),
        on_terminate=schedule_finish if leader_exits_during_cleanup else None,
    )
    _patch_spawn(monkeypatch, fake_proc, fake_job, events)
    managed = await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path)

    async def run_cleanup_after_handled_cancel() -> tuple[bool, int]:
        current = asyncio.current_task()
        assert current is not None
        try:
            prior_cancel_ready.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        assert current.cancelling() == 1
        result = await managed.terminate(
            timeout_seconds=1.0 if leader_exits_during_cleanup else 0.02
        )
        return result, current.cancelling()

    runner = asyncio.create_task(run_cleanup_after_handled_cancel())
    await asyncio.wait_for(prior_cancel_ready.wait(), timeout=1.0)
    runner.cancel()

    result, cancelling_after = await asyncio.wait_for(runner, timeout=1.0)
    assert result is leader_exits_during_cleanup
    assert cancelling_after == 1
    assert managed.close() is True


_DRIVER_BOOTSTRAP = (
    "import importlib.util, sys; "
    "spec = importlib.util.spec_from_file_location('_win_job_proc_driver', sys.argv[1]); "
    "assert spec and spec.loader; mod = importlib.util.module_from_spec(spec); "
    "spec.loader.exec_module(mod); mod._native_driver_main(sys.argv[2:])"
)


class _JobBasicLimitInfo(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    )


class _IoCounters(ctypes.Structure):
    _fields_ = (
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    )


class _JobExtendedLimitInfo(ctypes.Structure):
    _fields_ = (
        ("BasicLimitInformation", _JobBasicLimitInfo),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


class _JobBasicAccountingInfo(ctypes.Structure):
    _fields_ = (
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    )


class _ThreadEntry(ctypes.Structure):
    _fields_ = (
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_int32),
        ("tpDeltaPri", ctypes.c_int32),
        ("dwFlags", ctypes.c_uint32),
    )


def _win_error() -> OSError:
    win = cast(Any, ctypes)
    return cast(OSError, win.WinError(win.get_last_error()))


def _kernel32() -> Any:
    k32 = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
    u32, ptr, c_int = ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int
    for name, args, res in (
        ("CreateJobObjectW", [ptr, ctypes.c_wchar_p], ptr),
        ("SetInformationJobObject", [ptr, c_int, ptr, u32], c_int),
        ("AssignProcessToJobObject", [ptr, ptr], c_int),
        (
            "QueryInformationJobObject",
            [ptr, c_int, ptr, u32, ctypes.POINTER(u32)],
            c_int,
        ),
        ("IsProcessInJob", [ptr, ptr, ctypes.POINTER(c_int)], c_int),
        ("OpenProcess", [u32, c_int, u32], ptr),
        ("WaitForSingleObject", [ptr, u32], u32),
        ("GetExitCodeProcess", [ptr, ctypes.POINTER(u32)], c_int),
        ("TerminateProcess", [ptr, u32], c_int),
        ("CreateToolhelp32Snapshot", [u32, u32], ptr),
        ("Thread32First", [ptr, ptr], c_int),
        ("Thread32Next", [ptr, ptr], c_int),
        ("OpenThread", [u32, c_int, u32], ptr),
        ("SuspendThread", [ptr], u32),
        ("ResumeThread", [ptr], u32),
        ("CloseHandle", [ptr], c_int),
    ):
        fn = getattr(k32, name)
        fn.argtypes, fn.restype = args, res
    return k32


def _primary_thread_suspend_count(pid: int) -> int:
    """Return the primary thread's suspend count using documented Win32 Toolhelp32."""
    k32 = _kernel32()
    invalid_handle = ctypes.c_void_p(-1).value
    snapshot = k32.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
    if not snapshot or snapshot == invalid_handle:
        raise _win_error()
    try:
        entry = _ThreadEntry(dwSize=ctypes.sizeof(_ThreadEntry))
        found = k32.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32OwnerProcessID == pid:
                thread = k32.OpenThread(
                    0x2, 0, int(entry.th32ThreadID)
                )  # THREAD_SUSPEND_RESUME
                if not thread:
                    raise _win_error()
                try:
                    previous = int(k32.SuspendThread(thread))
                    if previous == 0xFFFFFFFF:
                        raise _win_error()
                    if int(k32.ResumeThread(thread)) == 0xFFFFFFFF:
                        raise _win_error()
                    return previous
                finally:
                    k32.CloseHandle(thread)
            found = k32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snapshot)
    raise OSError(f"could not find the primary thread for process {pid}")


class _WindowsProcessHandle:
    """Retained Win32 process handle that raises on query/wait API failures."""

    _ACCESS = 0x00100000 | 0x1000 | 0x1  # SYNCHRONIZE | QUERY_LIMITED_INFO | TERMINATE

    def __init__(self, handle: int, k32: Any) -> None:
        self._handle: int | None = handle
        self._k32 = k32

    @property
    def raw_handle(self) -> int:
        if self._handle is None:
            raise OSError("process handle already closed")
        return self._handle

    @classmethod
    def open(cls, pid: int) -> _WindowsProcessHandle:
        k32 = _kernel32()
        handle = k32.OpenProcess(cls._ACCESS, 0, pid)
        if not handle:
            raise _win_error()
        return cls(int(handle), k32)

    def wait_exited(self, timeout_ms: int) -> bool:
        status = int(self._k32.WaitForSingleObject(self.raw_handle, timeout_ms))
        if status == 0:
            return True
        if status == 0x102:
            return False
        raise _win_error()

    def is_alive(self) -> bool:
        code = ctypes.c_uint32(0)
        if not self._k32.GetExitCodeProcess(self.raw_handle, ctypes.byref(code)):
            raise _win_error()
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


class _WindowsOuterJob:
    """Real outer KILL_ON_JOB_CLOSE Job Object (no breakaway) for nested Job tests."""

    def __init__(self, handle: int, k32: Any) -> None:
        self._handle: int | None = handle
        self._k32 = k32

    @classmethod
    def create(cls) -> _WindowsOuterJob:
        k32 = _kernel32()
        handle = k32.CreateJobObjectW(None, None)
        if not handle:
            raise _win_error()
        job = cls(int(handle), k32)
        limits = _JobExtendedLimitInfo()
        limits.BasicLimitInformation.LimitFlags = (
            0x2000  # JOB_OBJECT_LIMIT_KILL_ON_CLOSE
        )
        if not k32.SetInformationJobObject(
            job._require(), 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            error = _win_error()
            job.close()
            raise error
        return job

    def _require(self) -> int:
        if self._handle is None:
            raise OSError("outer Job Object is closed")
        return self._handle

    def assign(self, pid: int) -> None:
        proc = self._k32.OpenProcess(0x1 | 0x100, 0, pid)
        if not proc:
            raise _win_error()
        try:
            if not self._k32.AssignProcessToJobObject(self._require(), proc):
                raise _win_error()
        finally:
            self._k32.CloseHandle(proc)

    def contains(self, proc_handle: _WindowsProcessHandle) -> bool:
        in_job = ctypes.c_int(0)
        if not self._k32.IsProcessInJob(
            proc_handle.raw_handle, self._require(), ctypes.byref(in_job)
        ):
            raise _win_error()
        return bool(in_job.value)

    def active_processes(self) -> int:
        info = _JobBasicAccountingInfo()
        if not self._k32.QueryInformationJobObject(
            self._require(), 1, ctypes.byref(info), ctypes.sizeof(info), None
        ):
            raise _win_error()
        return int(info.ActiveProcesses)

    def close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        if not self._k32.CloseHandle(handle):
            raise _win_error()


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


async def _wait_until_async(
    predicate: Callable[[], bool], *, timeout: float = 5.0
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


def _remaining_timeout(deadline: float) -> float:
    return max(deadline - time.monotonic(), 0.0)


def _wait_for_pid(
    path: Path, *, timeout: float = 10.0, abort_if: Callable[[], bool] | None = None
) -> int:
    pid_text = ""

    def ready() -> bool:
        nonlocal pid_text
        if abort_if is not None and abort_if():
            return True
        if path.is_file():
            pid_text = path.read_text(encoding="utf-8").strip()
            return bool(pid_text)
        return False

    if not _wait_until(ready, timeout=timeout) or not pid_text:
        raise AssertionError(f"Timed out waiting for {path}")
    return int(pid_text)


def _write_tree_scripts(
    tmp_path: Path,
    *,
    parent_exit_code: int | None,
    gate_file: Path | None = None,
    inherit_output: bool = False,
) -> tuple[Path, Path, Path]:
    child_pid_file = tmp_path / "child.pid"
    child_ready_file = tmp_path / "child.ready"
    child_script, parent_script = tmp_path / "child.py", tmp_path / "parent.py"
    child_body = (
        "import pathlib, sys, time\n"
        "sys.stdout.write('child-out\\n'); sys.stdout.flush()\n"
        f"pathlib.Path({str(child_ready_file)!r}).write_text('ready', encoding='utf-8')\n"
        "time.sleep(30)\n"
        if inherit_output
        else "import time\ntime.sleep(30)\n"
    )
    child_script.write_text(child_body, encoding="utf-8")
    gate = (
        f"while not pathlib.Path({str(gate_file)!r}).is_file():\n    time.sleep(0.01)\n"
        if gate_file is not None
        else ""
    )
    tail = (
        f"sys.exit({parent_exit_code})\n"
        if parent_exit_code is not None
        else "time.sleep(30)\n"
    )
    child_stdio = (
        "stdin=subprocess.DEVNULL"
        if inherit_output
        else "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
    )
    parent_script.write_text(
        "import pathlib, subprocess, sys, time\n"
        "sys.stdout.write('out-ok\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('err-ok\\n'); sys.stderr.flush()\n"
        f"c = subprocess.Popen([sys.executable, {str(child_script)!r}], {child_stdio})\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid), encoding='utf-8')\n"
        f"{gate}{tail}",
        encoding="utf-8",
    )
    return parent_script, child_pid_file, child_ready_file


class _TrackedRealJob:
    """Thin proxy around a real WindowsJob to observe close and inject assign failure."""

    def __init__(
        self, real_job: WindowsJob, *, on_assign: Callable[[int], None] | None = None
    ) -> None:
        self._real = real_job
        self._on_assign = on_assign
        self.assigned = self.closed = False

    def assign(self, process_id: int) -> None:
        self.assigned = True
        if self._on_assign is not None:
            self._on_assign(process_id)
        self._real.assign(process_id)

    def active_processes(self) -> int:
        return self._real.active_processes()

    def clear_kill_on_close(self) -> None:
        self._real.clear_kill_on_close()

    def terminate(self) -> None:
        self._real.terminate()

    def close(self) -> None:
        self._real.close()
        self.closed = True


async def _driver_cancel_scenario(tmp_path: Path, *, exited_leader: bool) -> None:
    gate_file = tmp_path / "leader_exit.go" if exited_leader else None
    parent_script, child_pid_file, _ = _write_tree_scripts(
        tmp_path, parent_exit_code=0 if exited_leader else None, gate_file=gate_file
    )
    out_path, err_path = tmp_path / "stdout.log", tmp_path / "stderr.log"
    with out_path.open("w+b") as out_f, err_path.open("w+b") as err_f:
        managed = await spawn_in_windows_job(
            [sys.executable, str(parent_script)],
            cwd=tmp_path,
            stdout=out_f,
            stderr=err_f,
        )
        leader_handle = _WindowsProcessHandle.open(managed.pid)
        child_handle: _WindowsProcessHandle | None = None
        try:
            child_handle = _WindowsProcessHandle.open(_wait_for_pid(child_pid_file))
            assert child_handle.is_alive() is True
            if exited_leader:
                assert gate_file is not None
                gate_file.write_text("go", encoding="utf-8")
                assert await managed.wait() == 0
                assert leader_handle.wait_exited(2000) is True
                assert leader_handle.is_alive() is False
                assert child_handle.is_alive() is True
            else:
                assert leader_handle.is_alive() is True
                wait_task = asyncio.create_task(managed.wait())
                await asyncio.sleep(0)
                wait_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await wait_task
            emptied = await managed.terminate(timeout_seconds=2.0)
            assert emptied is True and managed.returncode is not None
            assert leader_handle.wait_exited(500) is True
            assert leader_handle.is_alive() is False
            assert child_handle.wait_exited(500) is True
            assert child_handle.is_alive() is False
            assert managed.close() is True
        finally:
            managed.close()
            leader_handle.terminate_and_close()
            if child_handle is not None:
                child_handle.terminate_and_close()
    assert out_path.read_text(encoding="utf-8").splitlines() == ["out-ok"]
    assert err_path.read_text(encoding="utf-8").splitlines() == ["err-ok"]


_DRIVER_STARTUP_TIMEOUT_SECONDS = 10.0
_DRIVER_STEP_TIMEOUT_SECONDS = 2.0
_DRIVER_EXIT_VERIFY_TIMEOUT_SECONDS = 0.5
_DRIVER_EXIT_GRACE_SECONDS = 2.0
_DRIVER_DEFAULT_TIMEOUT_SECONDS = 15.0
_CANCEL_INHERITED_PIPE_DRIVER_TIMEOUT_SECONDS = (
    _DRIVER_STARTUP_TIMEOUT_SECONDS
    + 4 * _DRIVER_STEP_TIMEOUT_SECONDS
    + _DRIVER_EXIT_VERIFY_TIMEOUT_SECONDS
    + _DRIVER_EXIT_GRACE_SECONDS
)


async def _driver_cancel_inherited_pipe_scenario(tmp_path: Path) -> None:
    """Abort cleanup when an exited leader's child still holds an inherited PIPE.

    Ordinary exit with inherited PIPE handles is outside the runner contract
    (WindowsJobProcess exposes no stream readers and the Bash runner redirects
    to files), so this case proves abort termination/Job closure rather than
    ordinary release_on_exit().
    """
    gate_file = tmp_path / "leader_exit.go"
    parent_script, child_pid_file, child_ready_file = _write_tree_scripts(
        tmp_path, parent_exit_code=0, gate_file=gate_file, inherit_output=True
    )
    managed = await spawn_in_windows_job(
        [sys.executable, str(parent_script)],
        cwd=tmp_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    leader_handle = _WindowsProcessHandle.open(managed.pid)
    child_handle: _WindowsProcessHandle | None = None
    wait_task: asyncio.Task[int] | None = None
    startup_deadline = time.monotonic() + _DRIVER_STARTUP_TIMEOUT_SECONDS
    try:
        child_pid = _wait_for_pid(
            child_pid_file,
            timeout=_remaining_timeout(startup_deadline),
            abort_if=lambda: not leader_handle.is_alive(),
        )
        child_handle = _WindowsProcessHandle.open(child_pid)
        assert (
            await _wait_until_async(
                child_ready_file.is_file, timeout=_remaining_timeout(startup_deadline)
            )
            is True
        )
        assert leader_handle.is_alive() is True
        assert child_handle.is_alive() is True

        wait_task = asyncio.create_task(managed.wait())
        await asyncio.sleep(0)
        assert wait_task.done() is False

        gate_file.write_text("go", encoding="utf-8")
        assert (
            leader_handle.wait_exited(int(_DRIVER_STEP_TIMEOUT_SECONDS * 1000)) is True
        )
        assert leader_handle.is_alive() is False
        assert (
            await _wait_until_async(
                lambda: managed.returncode == 0, timeout=_DRIVER_STEP_TIMEOUT_SECONDS
            )
            is True
        )
        await asyncio.sleep(0)
        assert child_handle.is_alive() is True
        # Fails on 3.13.15+ / 3.14.7+: wait() then wakes at process exit (gh-119710).
        assert wait_task.done() is False

        emptied = await managed.terminate(timeout_seconds=_DRIVER_STEP_TIMEOUT_SECONDS)
        assert emptied is True and managed.returncode == 0
        assert (
            child_handle.wait_exited(int(_DRIVER_EXIT_VERIFY_TIMEOUT_SECONDS * 1000))
            is True
        )
        assert child_handle.is_alive() is False
        assert managed.close() is True
        assert (
            await asyncio.wait_for(wait_task, timeout=_DRIVER_STEP_TIMEOUT_SECONDS) == 0
        )
    finally:
        if wait_task is not None and not wait_task.done():
            wait_task.cancel()
            with suppress(asyncio.CancelledError):
                await wait_task
        managed.close()
        leader_handle.terminate_and_close()
        if child_handle is not None:
            child_handle.terminate_and_close()


async def _driver_release_scenario(tmp_path: Path, *, exit_code: int) -> None:
    parent_script, child_pid_file, child_ready_file = _write_tree_scripts(
        tmp_path, parent_exit_code=exit_code, inherit_output=True
    )
    out_path, err_path = tmp_path / "stdout.log", tmp_path / "stderr.log"
    with out_path.open("w+b") as out_f, err_path.open("w+b") as err_f:
        managed = await spawn_in_windows_job(
            [sys.executable, str(parent_script)],
            cwd=tmp_path,
            stdout=out_f,
            stderr=err_f,
        )
        startup_deadline = time.monotonic() + 10.0
        assert (
            await asyncio.wait_for(
                managed.wait(), timeout=_remaining_timeout(startup_deadline)
            )
            == exit_code
        )
        _wait_for_pid(child_pid_file, timeout=_remaining_timeout(startup_deadline))
        assert (
            await _wait_until_async(
                child_ready_file.is_file, timeout=_remaining_timeout(startup_deadline)
            )
            is True
        )
        assert (
            _wait_until(
                (tmp_path / "release.go").is_file,
                timeout=_remaining_timeout(startup_deadline),
            )
            is True
        )
        assert managed.release_on_exit() is True
    assert out_path.read_text(encoding="utf-8").splitlines() == ["out-ok", "child-out"]
    assert err_path.read_text(encoding="utf-8").splitlines() == ["err-ok"]


async def _driver_startup_failure_scenario(tmp_path: Path, *, mode: str) -> None:
    tracked_jobs: list[_TrackedRealJob] = []
    captured_handles: list[_WindowsProcessHandle] = []
    recorded_creationflags: list[int] = []
    spy_error: list[BaseException] = []
    marker_file = tmp_path / f"started_{mode}.txt"
    orig_create = _windows_job_process.create_windows_job
    orig_resume = _windows_job_process.resume_primary_thread
    orig_create_exec = asyncio.create_subprocess_exec
    orig_connect = asyncio.base_subprocess.BaseSubprocessTransport._connect_pipes
    spawn_task: asyncio.Task[object] | None = None

    def capture_suspended(pid: int) -> None:
        handle = _WindowsProcessHandle.open(pid)
        captured_handles.append(handle)
        assert handle.is_alive() is True
        assert _primary_thread_suspend_count(pid) >= 1

    def wrapped_create() -> WindowsJob:
        on_assign: Callable[[int], None] | None = None
        if mode == "fail_assign":

            def fail_assign(pid: int) -> None:
                capture_suspended(pid)
                raise OSError(f"injected assign failure {pid}")

            on_assign = fail_assign
        proxy = _TrackedRealJob(orig_create(), on_assign=on_assign)
        tracked_jobs.append(proxy)
        return proxy

    def wrapped_resume(pid: int) -> None:
        if mode == "fail_resume":
            capture_suspended(pid)
            raise OSError(f"injected resume failure {pid}")
        orig_resume(pid)

    async def spy_create_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        recorded_creationflags.append(int(kwargs.get("creationflags", 0)))
        return await orig_create_exec(*args, **kwargs)

    async def spy_connect(self: Any, waiter: Any) -> None:
        try:
            if (
                mode == "startup_cancel"
                and self._pid is not None
                and not captured_handles
            ):
                capture_suspended(int(self._pid))
                assert spawn_task is not None
                spawn_task.cancel()
        except Exception as exc:
            spy_error.append(exc)
            if spawn_task is not None and not spawn_task.done():
                spawn_task.cancel()
        finally:
            await orig_connect(self, waiter)

    _windows_job_process.create_windows_job = wrapped_create
    _windows_job_process.resume_primary_thread = wrapped_resume
    asyncio.create_subprocess_exec = spy_create_exec
    if mode == "startup_cancel":
        asyncio.base_subprocess.BaseSubprocessTransport._connect_pipes = spy_connect  # type: ignore[method-assign]
    try:
        argv = [
            sys.executable,
            "-c",
            f"import pathlib, time; pathlib.Path({str(marker_file)!r}).write_text('ran', encoding='utf-8'); time.sleep(30)",
        ]
        out_path, err_path = tmp_path / f"{mode}.out", tmp_path / f"{mode}.err"
        with out_path.open("w+b") as out_f, err_path.open("w+b") as err_f:
            if mode == "startup_cancel":
                spawn_task = asyncio.create_task(
                    spawn_in_windows_job(argv, cwd=tmp_path, stdout=out_f, stderr=err_f)
                )
                cancelled = False
                try:
                    await spawn_task
                except asyncio.CancelledError:
                    cancelled = True
                except BaseException:
                    if spy_error:
                        raise spy_error[0]
                    raise
                if spy_error:
                    raise spy_error[0]
                assert cancelled is True
                assert len(tracked_jobs) == 1 and tracked_jobs[0].assigned is False
            else:
                with pytest.raises(
                    OSError, match=f"injected {mode.removeprefix('fail_')} failure"
                ):
                    await spawn_in_windows_job(
                        argv, cwd=tmp_path, stdout=out_f, stderr=err_f
                    )
        assert len(recorded_creationflags) == 1
        assert (recorded_creationflags[0] & CREATE_SUSPENDED) == CREATE_SUSPENDED
        assert len(tracked_jobs) == 1 and tracked_jobs[0].closed is True
        assert len(captured_handles) == 1
        assert captured_handles[0].wait_exited(2000) is True
        assert captured_handles[0].is_alive() is False
        assert not marker_file.exists()
    finally:
        _windows_job_process.create_windows_job = orig_create
        _windows_job_process.resume_primary_thread = orig_resume
        asyncio.create_subprocess_exec = orig_create_exec
        asyncio.base_subprocess.BaseSubprocessTransport._connect_pipes = orig_connect  # type: ignore[method-assign]
        for handle in captured_handles:
            handle.terminate_and_close()


def _native_driver_main(argv: list[str]) -> None:
    if sys.platform != "win32":
        raise OSError("Windows ProactorEventLoop is only available on Windows")
    mode, work_dir = argv[0], Path(argv[1])
    proactor_cls = asyncio.ProactorEventLoop

    async def runner() -> None:
        assert isinstance(asyncio.get_running_loop(), proactor_cls)
        if mode in {"cancel_live", "cancel_exited"}:
            await _driver_cancel_scenario(
                work_dir, exited_leader=mode == "cancel_exited"
            )
        elif mode == "cancel_inherited_pipe":
            await _driver_cancel_inherited_pipe_scenario(work_dir)
        elif mode == "release":
            await _driver_release_scenario(work_dir, exit_code=int(argv[2]))
        elif mode in {"startup_cancel", "fail_assign", "fail_resume"}:
            await _driver_startup_failure_scenario(work_dir, mode=mode)
        else:
            raise ValueError(f"Unknown driver mode: {mode}")

    asyncio.run(runner(), loop_factory=proactor_cls)


def _assert_driver_ok(
    proc: subprocess.Popen[bytes],
    err_file: Path,
    *,
    timeout: float = _DRIVER_DEFAULT_TIMEOUT_SECONDS,
) -> None:
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        try:
            stderr_text = err_file.read_text(encoding="utf-8", errors="replace")
        except OSError as read_exc:
            stderr_text = f"<unable to read stderr: {read_exc}>"
        raise AssertionError(
            f"driver timed out after {timeout:.1f}s:\n{stderr_text}"
        ) from exc
    stderr_text = err_file.read_text(encoding="utf-8", errors="replace")
    assert returncode == 0, f"driver exited {returncode}:\n{stderr_text}"


@contextmanager
def _outer_job_driver(
    tmp_path: Path, mode: str, *extra_args: str
) -> Iterator[tuple[_WindowsOuterJob, subprocess.Popen[bytes], Path]]:
    err_file = tmp_path / f"driver_{mode}.err"
    outer_job = _WindowsOuterJob.create()
    proc: subprocess.Popen[bytes] | None = None
    try:
        with err_file.open("wb") as err_handle:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _DRIVER_BOOTSTRAP,
                    str(Path(__file__).resolve()),
                    mode,
                    str(tmp_path),
                    *extra_args,
                ],
                cwd=tmp_path,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_handle,
                creationflags=CREATE_NEW_PROCESS_GROUP
                | CREATE_SUSPENDED
                | CREATE_NO_WINDOW,
            )
        outer_job.assign(proc.pid)
        resume_primary_thread(proc.pid)
        yield outer_job, proc, err_file
    finally:
        try:
            if proc is not None and proc.poll() is None:
                with suppress(OSError, subprocess.TimeoutExpired):
                    proc.kill()
                    proc.wait(timeout=2.0)
        finally:
            with suppress(OSError):
                outer_job.close()


def _run_outer_job_scenario(
    tmp_path: Path,
    mode: str,
    *,
    driver_timeout: float = _DRIVER_DEFAULT_TIMEOUT_SECONDS,
) -> None:
    with _outer_job_driver(tmp_path, mode) as (outer_job, proc, err_file):
        _assert_driver_ok(proc, err_file, timeout=driver_timeout)
        assert (
            _wait_until(lambda: outer_job.active_processes() == 0, timeout=2.0) is True
        )


def test_surfaces_driver_stderr_when_driver_wait_times_out_while_running(
    tmp_path: Path,
) -> None:
    err_file = tmp_path / "hanging.err"
    proc: subprocess.Popen[bytes] | None = None
    try:
        with err_file.open("wb") as err_handle:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import sys, time; sys.stderr.write('stuck-driver\\n'); "
                    "sys.stderr.flush(); time.sleep(30)",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_handle,
            )
        assert (
            _wait_until(
                lambda: (
                    "stuck-driver"
                    in err_file.read_text(encoding="utf-8", errors="replace")
                ),
                timeout=5.0,
            )
            is True
        )
        with pytest.raises(
            AssertionError, match=r"(?s)driver timed out after 0\.1s:.*stuck-driver"
        ):
            _assert_driver_ok(proc, err_file, timeout=0.1)
        assert proc.poll() is None
    finally:
        if proc is not None:
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait(timeout=2.0)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("mode", ["cancel_live", "cancel_exited"])
@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Proactor Job test")
def test_windows_native_proactor_terminate_stops_live_and_exited_leader_before_close(
    tmp_path: Path, mode: str
) -> None:
    """Native Proactor proof inside an outer Job: terminate() stops tree before close."""
    _run_outer_job_scenario(tmp_path, mode)


@pytest.mark.timeout(30)
@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Proactor Job test")
def test_windows_native_proactor_terminate_cleans_up_child_holding_inherited_pipe(
    tmp_path: Path,
) -> None:
    """Native Proactor proof: abort terminate() stops a child holding an inherited PIPE."""
    _run_outer_job_scenario(
        tmp_path,
        "cancel_inherited_pipe",
        driver_timeout=_CANCEL_INHERITED_PIPE_DRIVER_TIMEOUT_SECONDS,
    )


@pytest.mark.timeout(30)
@pytest.mark.parametrize("exit_code", [0, 7])
@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Proactor Job test")
def test_windows_native_proactor_release_on_exit_preserves_child_in_outer_job(
    tmp_path: Path, exit_code: int
) -> None:
    """Native Proactor proof: ordinary exit 0/7 keeps child with inherited files alive."""
    child_handle: _WindowsProcessHandle | None = None
    try:
        with _outer_job_driver(tmp_path, "release", str(exit_code)) as (
            outer_job,
            proc,
            err_file,
        ):
            try:
                child_pid = _wait_for_pid(
                    tmp_path / "child.pid", abort_if=lambda: proc.poll() is not None
                )
            except AssertionError:
                _assert_driver_ok(proc, err_file)
                raise
            child_handle = _WindowsProcessHandle.open(child_pid)
            assert child_handle.is_alive() is True
            assert outer_job.contains(child_handle) is True

            (tmp_path / "release.go").write_text("go", encoding="utf-8")
            _assert_driver_ok(proc, err_file)

            assert child_handle.wait_exited(1500) is False
            assert child_handle.is_alive() is True
            assert outer_job.contains(child_handle) is True

            outer_job.close()
            assert child_handle.wait_exited(2000) is True
            assert child_handle.is_alive() is False
    finally:
        if child_handle is not None:
            child_handle.terminate_and_close()


@pytest.mark.timeout(30)
@pytest.mark.parametrize("mode", ["startup_cancel", "fail_assign", "fail_resume"])
@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Proactor Job test")
def test_windows_native_proactor_startup_cancel_and_setup_failures_clean_up(
    tmp_path: Path, mode: str
) -> None:
    """Native Proactor proof: startup cancel and assign/resume failure leave no child."""
    _run_outer_job_scenario(tmp_path, mode)


@pytest.mark.asyncio
@pytest.mark.parametrize("env", [None, {"K": "v"}])
async def test_spawn_in_windows_job_forwards_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str] | None
) -> None:
    seen: list[object] = []
    job, proc = _FakeJob([], active_sequence=(0,)), _FakeProcess(4243)
    _patch_spawn(monkeypatch, proc, job, [], captured_env=seen)
    arg = None if env is None else MappingProxyType(env)
    (await spawn_in_windows_job(["pwsh.exe"], cwd=tmp_path, env=arg)).close()
    assert seen == [env] and (env is None or type(seen[0]) is dict)
