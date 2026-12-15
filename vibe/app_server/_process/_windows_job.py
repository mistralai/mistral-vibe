"""Private Windows Job Object primitives for subprocess tree ownership.

Creates a Job Object configured with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``,
assigns a suspended child before its primary thread resumes so descendants
inherit Job membership, and supports full-tree termination. Leave breakaway
disabled so the job tracks descendants after the shell exits and Stop or job
closure can still terminate them.

Ordinary (non-cancelled) exit, including nonzero exit codes, is distinct:
closing the last Job handle terminates remaining members only while
``KILL_ON_JOB_CLOSE`` is set, so clearing that flag lets remaining
descendants survive after the handle closes without selecting specific
children or breaking away from an outer Job.

ADR 0001 ownership note: kept private under ``vibe.app_server._process`` for the
initial native Windows proof instead of reusing the two existing Job helpers:
- ``sandbox_helpers.processes.windows._JobObject`` lives in the external pinned
  ``mistralai-vibe-harness`` wheel, imports ``msvcrt``/``WinDLL`` eagerly, and
  lacks ``clear_kill_on_close`` and retryable handle-retaining ``close``.
- ``mistralai_vibe_local_harness.vibe._processes._windows_job.WindowsJob`` is
  first-party and the planned consolidation target once native Windows CI proves
  this contract, but lacks ``clear_kill_on_close``, ``resume_primary_thread``,
  retryable ``close``, and non-Windows lazy guards, and touches harness wheel/CI
  and CODEOWNERS boundaries outside this narrow proof draft.
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
import logging
import subprocess
import sys
from typing import Any, Protocol, cast

logger = logging.getLogger(__name__)

CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
CREATE_SUSPENDED = 0x4
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

_ERROR_INVALID_HANDLE = 6
_HANDLE_RETRY_ATTEMPTS = 2


def retry_job_op(op: Callable[[], None], *, action: str) -> bool:
    """Run a Job handle operation with bounded retry without masking primary errors."""
    for attempt in range(_HANDLE_RETRY_ATTEMPTS):
        try:
            op()
            return True
        except OSError as error:
            if (
                getattr(error, "winerror", None) == _ERROR_INVALID_HANDLE
                or attempt + 1 >= _HANDLE_RETRY_ATTEMPTS
            ):
                logger.warning("Failed to %s", action, exc_info=True)
                return False
    return False


class WindowsJob(Protocol):
    def assign(self, process_id: int) -> None: ...
    def active_processes(self) -> int: ...
    def clear_kill_on_close(self) -> None: ...
    def terminate(self) -> None: ...
    def close(self) -> None: ...


if sys.platform == "win32":
    from ctypes import wintypes

    _WIN = cast(Any, ctypes)
    _K32 = _WIN.WinDLL("kernel32", use_last_error=True)
    _H, _D, _B, _P = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.c_void_p

    def _winfn(name: str, argtypes: list[Any], restype: Any) -> Any:
        fn = getattr(_K32, name)
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    _CREATE_JOB = _winfn("CreateJobObjectW", [_P, wintypes.LPCWSTR], _H)
    _SET_JOB_INFO = _winfn("SetInformationJobObject", [_H, ctypes.c_int, _P, _D], _B)
    _ASSIGN_JOB = _winfn("AssignProcessToJobObject", [_H, _H], _B)
    _QUERY_JOB_INFO = _winfn(
        "QueryInformationJobObject", [_H, ctypes.c_int, _P, _D, ctypes.POINTER(_D)], _B
    )
    _TERMINATE_JOB = _winfn("TerminateJobObject", [_H, wintypes.UINT], _B)
    _OPEN_PROCESS = _winfn("OpenProcess", [_D, _B, _D], _H)
    _THREAD_SNAPSHOT = _winfn("CreateToolhelp32Snapshot", [_D, _D], _H)
    _THREAD_FIRST = _winfn("Thread32First", [_H, _P], _B)
    _THREAD_NEXT = _winfn("Thread32Next", [_H, _P], _B)
    _OPEN_THREAD = _winfn("OpenThread", [_D, _B, _D], _H)
    _RESUME_THREAD = _winfn("ResumeThread", [_H], _D)
    _CLOSE_HANDLE = _winfn("CloseHandle", [_H], _B)

    _JOB_BASIC_ACCOUNTING = 1
    _JOB_EXTENDED_LIMIT = 9
    _JOB_LIMIT_KILL_ON_CLOSE = 0x2000
    _PROCESS_TERMINATE = 0x1
    _PROCESS_SET_QUOTA = 0x100
    _THREAD_SUSPEND_RESUME = 0x2
    _TH32CS_SNAPTHREAD = 0x4
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _RESUME_THREAD_FAILED = 0xFFFFFFFF

    class _JobBasicLimitInfo(ctypes.Structure):
        _fields_ = (
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", _D),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", _D),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", _D),
            ("SchedulingClass", _D),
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
            ("TotalPageFaultCount", _D),
            ("TotalProcesses", _D),
            ("ActiveProcesses", _D),
            ("TotalTerminatedProcesses", _D),
        )

    class _ThreadEntry(ctypes.Structure):
        _fields_ = (
            ("dwSize", _D),
            ("cntUsage", _D),
            ("th32ThreadID", _D),
            ("th32OwnerProcessID", _D),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", _D),
        )

    def _last_winerror() -> OSError:
        return cast(OSError, _WIN.WinError(_WIN.get_last_error()))

    def _close_aux_handle(handle: int, label: str) -> None:
        if not _CLOSE_HANDLE(handle):
            logger.warning(
                "Failed to close Windows %s handle: %s", label, _last_winerror()
            )

    class _WindowsJobObject:
        def __init__(self, handle: int) -> None:
            self._handle: int | None = handle

        @classmethod
        def create(cls) -> _WindowsJobObject:
            handle = _CREATE_JOB(None, None)
            if not handle:
                raise _last_winerror()
            job = cls(cast(int, handle))
            limits = _JobExtendedLimitInfo()
            limits.BasicLimitInformation.LimitFlags = _JOB_LIMIT_KILL_ON_CLOSE
            if not _SET_JOB_INFO(
                job._require_handle(),
                _JOB_EXTENDED_LIMIT,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            ):
                error = _last_winerror()
                retry_job_op(
                    job.close,
                    action="close Windows Job Object handle after setup failure",
                )
                raise error
            return job

        def _require_handle(self) -> int:
            if self._handle is None:
                raise OSError("Windows Job Object is closed")
            return self._handle

        def assign(self, process_id: int) -> None:
            process = _OPEN_PROCESS(
                _PROCESS_TERMINATE | _PROCESS_SET_QUOTA, False, process_id
            )
            if not process:
                raise _last_winerror()
            try:
                if not _ASSIGN_JOB(self._require_handle(), process):
                    raise _last_winerror()
            finally:
                _close_aux_handle(cast(int, process), "process")

        def active_processes(self) -> int:
            accounting = _JobBasicAccountingInfo()
            if not _QUERY_JOB_INFO(
                self._require_handle(),
                _JOB_BASIC_ACCOUNTING,
                ctypes.byref(accounting),
                ctypes.sizeof(accounting),
                None,
            ):
                raise _last_winerror()
            return int(accounting.ActiveProcesses)

        def clear_kill_on_close(self) -> None:
            handle = self._require_handle()
            limits = _JobExtendedLimitInfo()
            if not _QUERY_JOB_INFO(
                handle,
                _JOB_EXTENDED_LIMIT,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
                None,
            ):
                raise _last_winerror()
            limits.BasicLimitInformation.LimitFlags &= ~_JOB_LIMIT_KILL_ON_CLOSE
            if not _SET_JOB_INFO(
                handle, _JOB_EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                raise _last_winerror()

        def terminate(self) -> None:
            if not _TERMINATE_JOB(self._require_handle(), 1):
                raise _last_winerror()

        def close(self) -> None:
            handle = self._handle
            if handle is None:
                return
            if not _CLOSE_HANDLE(handle):
                error = _last_winerror()
                if getattr(error, "winerror", None) == _ERROR_INVALID_HANDLE:
                    self._handle = None
                raise error
            self._handle = None

    def create_windows_job() -> WindowsJob:
        return _WindowsJobObject.create()

    def _resume_thread_by_id(thread_id: int) -> None:
        thread = _OPEN_THREAD(_THREAD_SUSPEND_RESUME, False, thread_id)
        if not thread:
            raise _last_winerror()
        try:
            if _RESUME_THREAD(thread) == _RESUME_THREAD_FAILED:
                raise _last_winerror()
        finally:
            _close_aux_handle(cast(int, thread), "thread")

    def resume_primary_thread(process_id: int) -> None:
        snapshot = _THREAD_SNAPSHOT(_TH32CS_SNAPTHREAD, 0)
        if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
            raise _last_winerror()
        try:
            entry = _ThreadEntry(dwSize=ctypes.sizeof(_ThreadEntry))
            found = _THREAD_FIRST(snapshot, ctypes.byref(entry))
            while found:
                if entry.th32OwnerProcessID == process_id:
                    _resume_thread_by_id(int(entry.th32ThreadID))
                    return
                found = _THREAD_NEXT(snapshot, ctypes.byref(entry))
        finally:
            _close_aux_handle(cast(int, snapshot), "thread snapshot")
        raise OSError(f"could not find the primary thread for process {process_id}")

else:

    def create_windows_job() -> WindowsJob:
        raise OSError("Windows Job Objects are only available on Windows")

    def resume_primary_thread(process_id: int) -> None:
        raise OSError(
            f"Windows primary thread resume is only available on Windows (pid={process_id})"
        )


__all__ = [
    "CREATE_NEW_PROCESS_GROUP",
    "CREATE_NO_WINDOW",
    "CREATE_SUSPENDED",
    "WindowsJob",
    "create_windows_job",
    "resume_primary_thread",
    "retry_job_op",
]
