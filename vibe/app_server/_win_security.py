"""Windows access rules for the shared app server (ADR 0023, "Endpoint").

The security descriptors are written in SDDL, built from the user's SID:
:func:`pipe_sddl` for the pipe, :func:`owner_only_dir_sddl` and
:func:`read_only_dir_sddl` for its directories. An existing directory is
read back ACE by ACE, with every SID as a full string, and checked by
:func:`owner_only_problem`. These parts are plain Python, tested on every OS.

The rest calls Win32 through ``ctypes`` and raises ``OSError`` off Windows.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from dataclasses import dataclass
import functools
import sys
from typing import Any, Final

SYSTEM_SID: Final = "S-1-5-18"
ADMINISTRATORS_SID: Final = "S-1-5-32-544"
# Every network logon: a client on another machine. A client of this machine
# through the redirector (\\localhost\pipe\) can keep its own token, without
# it, which is why the pipe also rejects remote clients.
NETWORK_SID: Final = "S-1-5-2"

_ACCESS_DENIED_ACE_TYPE: Final = 1
_INHERIT_ONLY_ACE: Final = 0x08
# On a directory: add a file or a subdirectory, write extended attributes,
# delete a child, write attributes, delete it, change its DACL or owner, and
# the generic rights that include them.
_DIRECTORY_WRITE_RIGHTS: Final = (
    0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000
) | (0x10000000 | 0x40000000 | 0x02000000)


def pipe_sddl(user_sid: str) -> str:
    """The user and SYSTEM may open the pipe, a network logon never: deny
    first, and a protected DACL, so nothing is inherited.
    """
    return f"O:{user_sid}D:P(D;;GA;;;NU)(A;;GA;;;{user_sid})(A;;GA;;;SY)"


def owner_only_dir_sddl(user_sid: str) -> str:
    """Only the user and SYSTEM, for the directory and what is created in it.
    The owner is set: an administrator's token would make Administrators the
    owner otherwise.
    """
    return f"O:{user_sid}D:P(A;OICI;FA;;;{user_sid})(A;OICI;FA;;;SY)"


def read_only_dir_sddl(user_sid: str) -> str:
    """The server's working directory: the user may list it, not write in it."""
    return f"O:{user_sid}D:P(A;OICI;FRFX;;;{user_sid})(A;OICI;FA;;;SY)"


@dataclass(frozen=True, slots=True)
class Ace:
    ace_type: int
    flags: int
    mask: int
    # Empty when the ACE type carries its SID elsewhere (object ACEs).
    sid: str

    @property
    def denies(self) -> bool:
        return self.ace_type == _ACCESS_DENIED_ACE_TYPE


@dataclass(frozen=True, slots=True)
class SecurityInfo:
    owner: str
    # None for a NULL DACL, which lets everyone in.
    dacl: tuple[Ace, ...] | None


def owner_only_problem(info: SecurityInfo, user_sid: str) -> str | None:
    """Why ``info`` is not owned by ``user_sid`` and open only to it and
    SYSTEM; None when it is. Any ACE but a deny one counts as letting its SID
    in, inherit-only ones too: they grant it on what is created inside.
    """
    if info.owner != user_sid:
        return f"it belongs to {info.owner or 'an unknown owner'}, not to {user_sid}"
    if info.dacl is None:
        return "it has no access control list, so everyone may open it"
    for ace in info.dacl:
        if ace.denies or ace.sid in {user_sid, SYSTEM_SID}:
            continue
        return f"it lets {ace.sid or 'an unknown account'} in"
    return None


def shared_parent_problem(info: SecurityInfo, user_sid: str) -> str | None:
    """Why ``info`` does not keep others from changing what a directory
    holds; None when it does. For a parent the server shares with other Vibe
    files (``$VIBE_HOME\\active``): owned by ``user_sid``, and only it, SYSTEM
    and Administrators may write in it or delete what it holds, as a home
    under the user's profile inherits. Inherit-only ACEs grant nothing on it.
    """
    if info.owner != user_sid:
        return f"it belongs to {info.owner or 'an unknown owner'}, not to {user_sid}"
    if info.dacl is None:
        return "it has no access control list, so everyone may write in it"
    trusted = {user_sid, SYSTEM_SID, ADMINISTRATORS_SID}
    for ace in info.dacl:
        if ace.denies or ace.flags & _INHERIT_ONLY_ACE or ace.sid in trusted:
            continue
        if ace.mask & _DIRECTORY_WRITE_RIGHTS:
            return f"it lets {ace.sid or 'an unknown account'} write in it"
    return None


# Win32 below: Windows only.

_TOKEN_BUFFER_BYTES: Final = 512
_ERROR_ACCESS_DENIED: Final = 5
_TOKEN_QUERY: Final = 0x0008
_TOKEN_USER: Final = 1
_TOKEN_ELEVATION: Final = 20
_TOKEN_STATISTICS: Final = 10
_PROCESS_QUERY_LIMITED_INFORMATION: Final = 0x1000
_STILL_ACTIVE: Final = 259
_SYNCHRONIZE: Final = 0x00100000
_WAIT_OBJECT_0: Final = 0
_DUPLICATE_SAME_ACCESS: Final = 0x2
# Long paths: QueryFullProcessImageNameW gives at most this many characters.
_IMAGE_PATH_CHARS: Final = 32768
_SDDL_REVISION_1: Final = 1
_SE_FILE_OBJECT: Final = 1
_SE_KERNEL_OBJECT: Final = 6
_OWNER_SECURITY_INFORMATION: Final = 0x1
_DACL_SECURITY_INFORMATION: Final = 0x4
_READ_CONTROL: Final = 0x00020000
_FILE_READ_ATTRIBUTES: Final = 0x80
_FILE_SHARE_ALL: Final = 0x7
_OPEN_EXISTING: Final = 3
_FILE_FLAG_BACKUP_SEMANTICS: Final = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT: Final = 0x00200000
_FILE_ATTRIBUTE_DIRECTORY: Final = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT: Final = 0x400
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION: Final = 9
_JOB_OBJECT_BASIC_PROCESS_ID_LIST: Final = 3
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: Final = 0x2000
_JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK: Final = 0x1000
_JOB_OBJECT_LIMIT_BREAKAWAY_OK: Final = 0x800
_JOB_PROCESS_IDS_LISTED: Final = 16
_ERROR_MORE_DATA: Final = 234
# The ACE types whose SID follows the access mask (ACCESS_ALLOWED_ACE and
# its siblings); object ACEs put a GUID there first.
_SID_AFTER_MASK_ACE_TYPES: Final = frozenset({0, 1, 2, 3, 9, 10, 13, 17, 18, 19})

PIPE_ACCESS_DUPLEX: Final = 0x3
FILE_FLAG_OVERLAPPED: Final = 0x40000000
FILE_FLAG_FIRST_PIPE_INSTANCE: Final = 0x00080000
# PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT are 0.
PIPE_REJECT_REMOTE_CLIENTS: Final = 0x8
PIPE_UNLIMITED_INSTANCES: Final = 255
PIPE_BUFFER_BYTES: Final = 64 * 1024


def _last_error() -> int:
    import ctypes

    return ctypes.get_last_error()  # pyright: ignore[reportAttributeAccessIssue]


def _win_error(code: int | None = None) -> OSError:
    import ctypes

    return ctypes.WinError(_last_error() if code is None else code)  # pyright: ignore[reportAttributeAccessIssue]


def _check(ok: object) -> None:
    if not ok:
        raise _win_error()


@functools.cache
def _api() -> Any:
    """kernel32 and advapi32 with their signatures. Raises ``OSError`` off
    Windows.
    """
    if sys.platform != "win32":
        raise OSError("Only Windows has this API")
    import ctypes
    from ctypes import wintypes

    kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
    advapi32: Any = ctypes.WinDLL("advapi32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
    handle = wintypes.HANDLE
    dword = wintypes.DWORD
    pointer = ctypes.c_void_p
    out_pointer = ctypes.POINTER(ctypes.c_void_p)
    out_dword = ctypes.POINTER(wintypes.DWORD)

    def declare(function: Any, restype: Any, *argtypes: Any) -> None:
        function.restype = restype
        function.argtypes = argtypes

    declare(kernel32.GetCurrentProcess, handle)
    declare(kernel32.SetConsoleCtrlHandler, wintypes.BOOL, pointer, wintypes.BOOL)
    declare(kernel32.OpenProcess, handle, dword, wintypes.BOOL, dword)
    declare(kernel32.CloseHandle, wintypes.BOOL, handle)
    declare(kernel32.GetExitCodeProcess, wintypes.BOOL, handle, out_dword)
    declare(kernel32.WaitForSingleObject, dword, handle, dword)
    declare(
        kernel32.DuplicateHandle,
        wintypes.BOOL,
        handle,
        handle,
        handle,
        ctypes.POINTER(handle),
        dword,
        wintypes.BOOL,
        dword,
    )
    declare(
        kernel32.GetProcessTimes,
        wintypes.BOOL,
        handle,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
    )
    declare(
        kernel32.QueryFullProcessImageNameW,
        wintypes.BOOL,
        handle,
        dword,
        wintypes.LPWSTR,
        out_dword,
    )
    declare(
        kernel32.PeekNamedPipe,
        wintypes.BOOL,
        handle,
        pointer,
        dword,
        out_dword,
        out_dword,
        out_dword,
    )
    declare(kernel32.LocalFree, pointer, pointer)
    declare(
        kernel32.CreateNamedPipeW,
        handle,
        wintypes.LPCWSTR,
        dword,
        dword,
        dword,
        dword,
        dword,
        dword,
        pointer,
    )
    declare(kernel32.CreateDirectoryW, wintypes.BOOL, wintypes.LPCWSTR, pointer)
    declare(
        kernel32.CreateFileW,
        handle,
        wintypes.LPCWSTR,
        dword,
        dword,
        pointer,
        dword,
        dword,
        handle,
    )
    declare(kernel32.GetFileInformationByHandle, wintypes.BOOL, handle, pointer)
    declare(
        kernel32.GetNamedPipeClientProcessId,
        wintypes.BOOL,
        handle,
        ctypes.POINTER(wintypes.ULONG),
    )
    declare(
        kernel32.IsProcessInJob,
        wintypes.BOOL,
        handle,
        handle,
        ctypes.POINTER(wintypes.BOOL),
    )
    declare(
        kernel32.QueryInformationJobObject,
        wintypes.BOOL,
        handle,
        ctypes.c_int,
        pointer,
        dword,
        out_dword,
    )
    declare(
        advapi32.OpenProcessToken, wintypes.BOOL, handle, dword, ctypes.POINTER(handle)
    )
    declare(
        advapi32.GetTokenInformation,
        wintypes.BOOL,
        handle,
        ctypes.c_int,
        pointer,
        dword,
        out_dword,
    )
    declare(
        advapi32.ConvertSidToStringSidW,
        wintypes.BOOL,
        pointer,
        ctypes.POINTER(wintypes.LPWSTR),
    )
    declare(
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW,
        wintypes.BOOL,
        wintypes.LPCWSTR,
        dword,
        out_pointer,
        ctypes.POINTER(wintypes.ULONG),
    )
    declare(
        advapi32.GetSecurityInfo,
        dword,
        handle,
        ctypes.c_int,
        dword,
        out_pointer,
        out_pointer,
        out_pointer,
        out_pointer,
        out_pointer,
    )
    declare(advapi32.GetAce, wintypes.BOOL, pointer, dword, out_pointer)
    declare(kernel32.CreateJobObjectW, handle, pointer, wintypes.LPCWSTR)
    declare(kernel32.AssignProcessToJobObject, wintypes.BOOL, handle, handle)
    declare(
        kernel32.SetInformationJobObject,
        wintypes.BOOL,
        handle,
        ctypes.c_int,
        pointer,
        dword,
    )
    declare(
        kernel32.GetSystemTimePreciseAsFileTime, None, ctypes.POINTER(ctypes.c_uint64)
    )
    return type("Win32", (), {"kernel32": kernel32, "advapi32": advapi32})


@contextlib.contextmanager
def _closing_handle(handle: int | None) -> Iterator[int]:
    if not handle or handle == _invalid_handle():
        raise _win_error()
    try:
        yield handle
    finally:
        _api().kernel32.CloseHandle(handle)


def _invalid_handle() -> int:
    import ctypes

    value = ctypes.c_void_p(-1).value
    assert value is not None
    return value


def _sid_string(sid: int | None) -> str:
    import ctypes
    from ctypes import wintypes

    text = wintypes.LPWSTR()
    _check(_api().advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)))
    try:
        return text.value or ""
    finally:
        _api().kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))


def _token_information(token: int, kind: int) -> Any:
    import ctypes
    from ctypes import wintypes

    # Enough for TOKEN_USER: a SID is at most 68 bytes.
    buffer = ctypes.create_string_buffer(_TOKEN_BUFFER_BYTES)
    returned = wintypes.DWORD()
    _check(
        _api().advapi32.GetTokenInformation(
            token, kind, buffer, _TOKEN_BUFFER_BYTES, ctypes.byref(returned)
        )
    )
    return buffer


@contextlib.contextmanager
def _process_token(process: int) -> Iterator[int]:
    import ctypes
    from ctypes import wintypes

    token = wintypes.HANDLE()
    _check(_api().advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)))
    with _closing_handle(token.value) as handle:
        yield handle


def _token_user_sid(token: int) -> str:
    import ctypes

    buffer = _token_information(token, _TOKEN_USER)
    # TOKEN_USER starts with the user's SID_AND_ATTRIBUTES, whose first
    # field is the SID pointer.
    return _sid_string(ctypes.c_void_p.from_buffer(buffer).value)


def current_user_sid() -> str:
    """This process's user SID, such as ``S-1-5-21-…-1001``."""
    with _process_token(_api().kernel32.GetCurrentProcess()) as token:
        return _token_user_sid(token)


def logon_session_hex(high_part: int, low_part: int) -> str:
    """A logon session id (a LUID) as the rendezvous key holds it: 16
    lowercase hex digits, its high part then its low part, each as an
    unsigned 32-bit number.
    """
    return f"{((high_part & 0xFFFFFFFF) << 32) | (low_part & 0xFFFFFFFF):016x}"


def current_logon_session() -> str:
    """This process's logon session (its token's ``AuthenticationId``), as
    :func:`logon_session_hex` writes it. Each logon has its own: a console
    or RDP session, ``runas`` as the same user, a scheduled task, an SSH
    connection; and with it its drive letters, network credentials and
    desktop.
    """
    import ctypes
    from ctypes import wintypes

    class Luid(ctypes.Structure):
        _fields_ = (("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG))

    class TokenStatistics(ctypes.Structure):
        _fields_ = (
            ("TokenId", Luid),
            ("AuthenticationId", Luid),
            ("ExpirationTime", ctypes.c_int64),
            ("TokenType", wintypes.DWORD),
            ("ImpersonationLevel", wintypes.DWORD),
            ("DynamicCharged", wintypes.DWORD),
            ("DynamicAvailable", wintypes.DWORD),
            ("GroupCount", wintypes.DWORD),
            ("PrivilegeCount", wintypes.DWORD),
            ("ModifiedId", Luid),
        )

    statistics = TokenStatistics()
    returned = wintypes.DWORD()
    with _process_token(_api().kernel32.GetCurrentProcess()) as token:
        _check(
            _api().advapi32.GetTokenInformation(
                token,
                _TOKEN_STATISTICS,
                ctypes.byref(statistics),
                ctypes.sizeof(statistics),
                ctypes.byref(returned),
            )
        )
    session = statistics.AuthenticationId
    return logon_session_hex(session.HighPart, session.LowPart)


def open_process(pid: int) -> int:
    """A handle to process ``pid`` that may read its token, times, parent,
    image and whether it exited; the caller closes it (:func:`close_handle`).
    While it is open, ``pid`` names that process, even once it exited.
    Raises ``OSError`` when the process is gone or cannot be opened.
    """
    process = _api().kernel32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid
    )
    if not process:
        raise _win_error()
    return process


def close_handle(handle: int) -> None:
    _api().kernel32.CloseHandle(handle)


def duplicate_handle(handle: int) -> int:
    """Another handle to the object of ``handle``, with the same access; the
    caller closes it.
    """
    import ctypes
    from ctypes import wintypes

    api = _api()
    current = api.kernel32.GetCurrentProcess()
    duplicate = wintypes.HANDLE()
    _check(
        api.kernel32.DuplicateHandle(
            current,
            handle,
            current,
            ctypes.byref(duplicate),
            0,
            False,
            _DUPLICATE_SAME_ACCESS,
        )
    )
    if not duplicate.value:
        raise _win_error()
    return duplicate.value


def process_has_exited(process: int) -> bool:
    """Whether the process of handle ``process`` has exited."""
    return _api().kernel32.WaitForSingleObject(process, 0) == _WAIT_OBJECT_0


def process_handle_user_sid(process: int) -> str:
    """The user SID of the token of the process of handle ``process``."""
    with _process_token(process) as token:
        return _token_user_sid(token)


def process_created(process: int) -> int:
    """When the process of handle ``process`` was created, in 100 ns since
    1601.
    """
    import ctypes

    created, exited, kernel, user = (ctypes.c_uint64() for _ in range(4))
    _check(
        _api().kernel32.GetProcessTimes(
            process,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
    )
    return created.value


def system_time() -> int:
    """Now, in 100 ns since 1601, as process creation times count."""
    import ctypes

    now = ctypes.c_uint64()
    _api().kernel32.GetSystemTimePreciseAsFileTime(ctypes.byref(now))
    return now.value


def new_job() -> int:
    """A new unnamed job object whose only limit is JOB_OBJECT_LIMIT_BREAKAWAY_
    OK: every process its members start is in it too, unless started with
    CREATE_BREAKAWAY_FROM_JOB. Without it that flag fails with access denied
    in this job, which breaks the commands, MCP servers, hooks and tools that
    ask for it. The caller closes it.
    """
    import ctypes

    api = _api()
    job = api.kernel32.CreateJobObjectW(None, None)
    if not job:
        raise _win_error()
    # The breakaway limits are set through the extended structure only: the
    # basic one fails with ERROR_INVALID_PARAMETER.
    limits = _extended_limits_type()()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_BREAKAWAY_OK
    try:
        _check(
            api.kernel32.SetInformationJobObject(
                job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            )
        )
    except OSError:
        close_handle(job)
        raise
    return job


def assign_to_job(job: int, process: int) -> None:
    """Put the process of handle ``process`` in ``job``. A process already
    in a job gets ``job`` nested in it (Windows 8 and later).
    """
    _check(_api().kernel32.AssignProcessToJobObject(job, process))


def join_new_job() -> int:
    """A new job (:func:`new_job`) this process is put in; its handle, which
    stays open for the process's life.
    """
    job = new_job()
    try:
        assign_to_job(job, _api().kernel32.GetCurrentProcess())
    except OSError:
        close_handle(job)
        raise
    return job


def process_in_job(process: int, job: int) -> bool:
    """Whether the process of handle ``process`` is in ``job``, or in a job
    nested in it.
    """
    import ctypes
    from ctypes import wintypes

    member = wintypes.BOOL()
    _check(_api().kernel32.IsProcessInJob(process, job, ctypes.byref(member)))
    return bool(member.value)


def process_image_path(pid: int) -> str:
    """The full path of the executable process ``pid`` runs. Raises
    ``OSError`` when the process is gone or cannot be opened.
    """
    import ctypes
    from ctypes import wintypes

    api = _api()
    process = open_process(pid)
    try:
        buffer = ctypes.create_unicode_buffer(_IMAGE_PATH_CHARS)
        size = wintypes.DWORD(_IMAGE_PATH_CHARS)
        _check(
            api.kernel32.QueryFullProcessImageNameW(
                process, 0, buffer, ctypes.byref(size)
            )
        )
        return buffer.value
    finally:
        close_handle(process)


def pipe_is_connected(handle: int) -> bool:
    """Whether a client still holds the other end of pipe instance
    ``handle``: false once it closed it, as when its process exited.
    """
    import ctypes
    from ctypes import wintypes

    available = wintypes.DWORD()
    return bool(
        _api().kernel32.PeekNamedPipe(
            handle, None, 0, None, ctypes.byref(available), None
        )
    )


def token_is_elevated() -> bool:
    """Whether this process runs with an elevated (administrator) token."""
    import ctypes
    from ctypes import wintypes

    # TOKEN_ELEVATION, exactly: a larger buffer fails with ERROR_BAD_LENGTH.
    elevation = wintypes.DWORD()
    returned = wintypes.DWORD()
    with _process_token(_api().kernel32.GetCurrentProcess()) as token:
        _check(
            _api().advapi32.GetTokenInformation(
                token,
                _TOKEN_ELEVATION,
                ctypes.byref(elevation),
                ctypes.sizeof(elevation),
                ctypes.byref(returned),
            )
        )
    return bool(elevation.value)


@functools.cache
def _extended_limits_type() -> Any:
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION, as a ctypes structure."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = (
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        )

    class ExtendedLimits(ctypes.Structure):
        _fields_ = (
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        )

    return ExtendedLimits


@dataclass(frozen=True, slots=True)
class JobState:
    """This process's immediate job object."""

    kills_on_close: bool
    # Children of its processes are not put in it (JOB_OBJECT_LIMIT_SILENT_
    # BREAKAWAY_OK), as in the job a launcher puts its one child in.
    silent_breakaway: bool
    process_count: int
    # Every process in it, or none when there are too many to list.
    process_ids: tuple[int, ...]


def launcher_job(job: JobState, pid: int) -> bool:
    """Whether ``job`` is the one a launcher puts process ``pid`` in, as uv's
    trampoline and CPython's venv launcher do: only ``pid`` is in it, and
    its children are not, so the job only ties ``pid`` to the launcher's
    life, and the launcher was started detached as the server.
    """
    return job.silent_breakaway and job.process_count == 1 and job.process_ids == (pid,)


def own_job() -> JobState | None:
    """This process's immediate job; None when it is in none. A job that
    job is nested in is not seen.
    """
    import ctypes
    from ctypes import wintypes

    api = _api()
    in_job = wintypes.BOOL()
    _check(
        api.kernel32.IsProcessInJob(
            api.kernel32.GetCurrentProcess(), None, ctypes.byref(in_job)
        )
    )
    if not in_job.value:
        return None

    class ProcessIdList(ctypes.Structure):
        _fields_ = (
            ("NumberOfAssignedProcesses", wintypes.DWORD),
            ("NumberOfProcessIdsInList", wintypes.DWORD),
            ("ProcessIdList", ctypes.c_size_t * _JOB_PROCESS_IDS_LISTED),
        )

    limits = _extended_limits_type()()
    _check(
        api.kernel32.QueryInformationJobObject(
            None,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
            None,
        )
    )
    flags = limits.BasicLimitInformation.LimitFlags
    listed = ProcessIdList()
    ids: tuple[int, ...] = ()
    if api.kernel32.QueryInformationJobObject(
        None,
        _JOB_OBJECT_BASIC_PROCESS_ID_LIST,
        ctypes.byref(listed),
        ctypes.sizeof(listed),
        None,
    ):
        count = min(listed.NumberOfProcessIdsInList, _JOB_PROCESS_IDS_LISTED)
        ids = tuple(listed.ProcessIdList[:count])
    elif _last_error() != _ERROR_MORE_DATA:
        raise _win_error()
    return JobState(
        kills_on_close=bool(flags & _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE),
        silent_breakaway=bool(flags & _JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK),
        process_count=listed.NumberOfAssignedProcesses,
        process_ids=ids,
    )


def restore_ctrl_c_for_children() -> None:
    """Undo the "Ctrl+C ignored" that a new process group starts with: it is
    inherited by every process the server starts, and a command a session
    runs must get its Ctrl+C. The server's own handler keeps it running.
    """
    _check(_api().kernel32.SetConsoleCtrlHandler(None, False))


def pid_is_running(pid: int) -> bool:
    """Whether process ``pid`` exists and has not exited. Never
    ``os.kill(pid, 0)`` on Windows: it terminates the process.
    """
    import ctypes
    from ctypes import wintypes

    api = _api()
    process = api.kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        # Gone, or another user's: it exists only if access was denied.
        return _last_error() == _ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        if not api.kernel32.GetExitCodeProcess(process, ctypes.byref(code)):
            return True
        return code.value == _STILL_ACTIVE
    finally:
        api.kernel32.CloseHandle(process)


@contextlib.contextmanager
def security_attributes(sddl: str) -> Iterator[Any]:
    """A non-inheritable ``SECURITY_ATTRIBUTES`` for ``sddl``, valid inside
    the block.
    """
    import ctypes
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = (
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        )

    api = _api()
    descriptor = ctypes.c_void_p()
    _check(
        api.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, _SDDL_REVISION_1, ctypes.byref(descriptor), None
        )
    )
    try:
        yield SecurityAttributes(
            ctypes.sizeof(SecurityAttributes), descriptor.value, False
        )
    finally:
        api.kernel32.LocalFree(descriptor)


def create_directory(path: str, sddl: str) -> None:
    """Create ``path`` with ``sddl``. Raises ``FileExistsError`` when
    something is already there, ``OSError`` otherwise.
    """
    import ctypes

    with security_attributes(sddl) as attributes:
        _check(_api().kernel32.CreateDirectoryW(path, ctypes.byref(attributes)))


def _security_info(handle: int, object_type: int) -> SecurityInfo:
    import ctypes

    api = _api()
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    error = api.advapi32.GetSecurityInfo(
        handle,
        object_type,
        _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        ctypes.byref(owner),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(descriptor),
    )
    if error:
        raise _win_error(error)
    try:
        owner_sid = _sid_string(owner.value) if owner.value else ""
        if not dacl.value:
            return SecurityInfo(owner_sid, None)
        # ACL: BYTE revision, BYTE pad, WORD size, WORD ace count, WORD pad.
        count = ctypes.c_uint16.from_address(dacl.value + 4).value
        aces: list[Ace] = []
        for index in range(count):
            ace = ctypes.c_void_p()
            _check(api.advapi32.GetAce(dacl, index, ctypes.byref(ace)))
            assert ace.value is not None
            # ACE_HEADER: BYTE type, BYTE flags, WORD size; then the mask.
            ace_type = ctypes.c_uint8.from_address(ace.value).value
            flags = ctypes.c_uint8.from_address(ace.value + 1).value
            mask = ctypes.c_uint32.from_address(ace.value + 4).value
            sid = (
                _sid_string(ace.value + 8)
                if ace_type in _SID_AFTER_MASK_ACE_TYPES
                else ""
            )
            aces.append(Ace(ace_type, flags, mask, sid))
        return SecurityInfo(owner_sid, tuple(aces))
    finally:
        api.kernel32.LocalFree(descriptor)


@dataclass(frozen=True, slots=True)
class DirectoryState:
    is_directory: bool
    is_reparse_point: bool
    security: SecurityInfo


def directory_state(path: str, *, follow: bool = False) -> DirectoryState:
    """What sits at ``path``: its kind and its owner and DACL, read through
    one handle. ``follow``: of what a link or junction there points to;
    otherwise of the link itself.
    """
    import ctypes

    api = _api()
    flags = _FILE_FLAG_BACKUP_SEMANTICS
    if not follow:
        flags |= _FILE_FLAG_OPEN_REPARSE_POINT
    handle = api.kernel32.CreateFileW(
        path,
        _READ_CONTROL | _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        flags,
        None,
    )
    with _closing_handle(handle) as opened:
        # BY_HANDLE_FILE_INFORMATION starts with dwFileAttributes.
        information = ctypes.create_string_buffer(64)
        _check(api.kernel32.GetFileInformationByHandle(opened, information))
        attributes = ctypes.c_uint32.from_buffer(information).value
        return DirectoryState(
            is_directory=bool(attributes & _FILE_ATTRIBUTE_DIRECTORY),
            is_reparse_point=bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT),
            security=_security_info(opened, _SE_FILE_OBJECT),
        )


def kernel_object_security(handle: int) -> SecurityInfo:
    """The owner and DACL of a kernel object, such as a pipe instance."""
    return _security_info(handle, _SE_KERNEL_OBJECT)


def create_pipe_instance(name: str, attributes: Any, *, first: bool) -> int:
    """A new overlapped, byte-mode instance of pipe ``name`` that rejects
    remote clients. ``first``: fail when any instance of that name exists,
    so the server never joins a pipe someone else made.
    """
    import ctypes

    open_mode = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED
    if first:
        open_mode |= FILE_FLAG_FIRST_PIPE_INSTANCE
    handle = _api().kernel32.CreateNamedPipeW(
        name,
        open_mode,
        PIPE_REJECT_REMOTE_CLIENTS,
        PIPE_UNLIMITED_INSTANCES,
        PIPE_BUFFER_BYTES,
        PIPE_BUFFER_BYTES,
        0,
        ctypes.byref(attributes),
    )
    if not handle or handle == _invalid_handle():
        raise _win_error()
    return handle


def pipe_client_pid(handle: int) -> int:
    """The pid of the client connected to pipe instance ``handle``."""
    import ctypes
    from ctypes import wintypes

    pid = wintypes.ULONG()
    _check(_api().kernel32.GetNamedPipeClientProcessId(handle, ctypes.byref(pid)))
    return pid.value


__all__ = [
    "ADMINISTRATORS_SID",
    "NETWORK_SID",
    "SYSTEM_SID",
    "Ace",
    "DirectoryState",
    "JobState",
    "SecurityInfo",
    "assign_to_job",
    "close_handle",
    "create_directory",
    "create_pipe_instance",
    "current_logon_session",
    "current_user_sid",
    "directory_state",
    "duplicate_handle",
    "join_new_job",
    "kernel_object_security",
    "launcher_job",
    "logon_session_hex",
    "new_job",
    "open_process",
    "own_job",
    "owner_only_dir_sddl",
    "owner_only_problem",
    "pid_is_running",
    "pipe_client_pid",
    "pipe_is_connected",
    "pipe_sddl",
    "process_created",
    "process_handle_user_sid",
    "process_has_exited",
    "process_image_path",
    "process_in_job",
    "read_only_dir_sddl",
    "restore_ctrl_c_for_children",
    "security_attributes",
    "shared_parent_problem",
    "system_time",
    "token_is_elevated",
]
