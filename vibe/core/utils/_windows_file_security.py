"""Read a Windows path's kind, owner and DACL; raises ``OSError`` off Windows."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from dataclasses import dataclass
import functools
import sys
from typing import Any, Final

INHERIT_ONLY_ACE: Final = 0x08

_ACCESS_DENIED_ACE_TYPE: Final = 1
_SE_FILE_OBJECT: Final = 1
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
# ACE types whose SID follows the mask; object ACEs put a GUID there first.
_SID_AFTER_MASK_ACE_TYPES: Final = frozenset({0, 1, 2, 3, 9, 10, 13, 17, 18, 19})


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


@dataclass(frozen=True, slots=True)
class DirectoryState:
    is_directory: bool
    is_reparse_point: bool
    security: SecurityInfo


def _win_error(code: int | None = None) -> OSError:
    import ctypes

    last = ctypes.get_last_error() if code is None else code  # pyright: ignore[reportAttributeAccessIssue]
    return ctypes.WinError(last)  # pyright: ignore[reportAttributeAccessIssue]


def _check(ok: object) -> None:
    if not ok:
        raise _win_error()


@functools.cache
def _api() -> Any:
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

    def declare(function: Any, restype: Any, *argtypes: Any) -> None:
        function.restype = restype
        function.argtypes = argtypes

    declare(kernel32.CloseHandle, wintypes.BOOL, handle)
    declare(kernel32.LocalFree, pointer, pointer)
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
        advapi32.ConvertSidToStringSidW,
        wintypes.BOOL,
        pointer,
        ctypes.POINTER(wintypes.LPWSTR),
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
    return type("Win32", (), {"kernel32": kernel32, "advapi32": advapi32})


@contextlib.contextmanager
def _closing_handle(handle: int | None) -> Iterator[int]:
    import ctypes

    if not handle or handle == ctypes.c_void_p(-1).value:
        raise _win_error()
    try:
        yield handle
    finally:
        _api().kernel32.CloseHandle(handle)


def sid_string(sid: int | None) -> str:
    """The SID at address ``sid``, such as ``S-1-5-18``."""
    import ctypes
    from ctypes import wintypes

    text = wintypes.LPWSTR()
    _check(_api().advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)))
    try:
        return text.value or ""
    finally:
        _api().kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))


def security_info(handle: int, object_type: int) -> SecurityInfo:
    """The owner and DACL of the ``object_type`` object behind ``handle``."""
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
        owner_sid = sid_string(owner.value) if owner.value else ""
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
                sid_string(ace.value + 8)
                if ace_type in _SID_AFTER_MASK_ACE_TYPES
                else ""
            )
            aces.append(Ace(ace_type, flags, mask, sid))
        return SecurityInfo(owner_sid, tuple(aces))
    finally:
        api.kernel32.LocalFree(descriptor)


def directory_state(path: str, *, follow: bool = False) -> DirectoryState:
    """Kind, owner and DACL of ``path``; ``follow`` reads a link's target instead."""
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
            security=security_info(opened, _SE_FILE_OBJECT),
        )


__all__ = [
    "INHERIT_ONLY_ACE",
    "Ace",
    "DirectoryState",
    "SecurityInfo",
    "directory_state",
    "security_info",
    "sid_string",
]
