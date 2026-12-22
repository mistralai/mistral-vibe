"""Shared OS descriptor setup for non-reaping POSIX process-exit notification.

Opens a selectable file descriptor that becomes readable when ``pid`` exits:
- Linux: ``os.pidfd_open`` (with an opt-in raw ``syscall(2)`` fallback for
  CPython builds compiled against kernel headers without the pidfd syscalls,
  such as some python-build-standalone builds, which lack ``os.pidfd_open``).
- macOS / BSD: ``select.kqueue`` with ``EVFILT_PROC`` / ``NOTE_EXIT``.

Returns ``None`` on unsupported platforms (such as Windows). Propagates
``ProcessLookupError`` and other ``OSError`` failures so each caller keeps its
own error policy (lease polling treats ``ESRCH`` as a vanished holder;
``PosixProcessGroup`` distinguishes an unreaped zombie from lost ownership).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
import os
import select
import sys
from typing import Protocol, cast

_SYS_PIDFD_OPEN = 434  # __NR_pidfd_open, same number on all Linux arches


def _always_ready() -> bool:
    return True


class _KqueueLike(Protocol):
    def control(
        self,
        changelist: Sequence[object] | None,
        max_events: int,
        timeout: float | None = None,
    ) -> Sequence[object]: ...
    def fileno(self) -> int: ...
    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class PosixExitDescriptor:
    """Selectable OS descriptor notifying when a POSIX process exits."""

    fd: int
    close: Callable[[], None]
    read_ready: Callable[[], bool] = _always_ready
    """Confirm exit after ``fd`` polls readable. Latches ``True`` once observed so a second call on one-shot ``kqueue`` cannot report ``False``."""


def int_attrs(module: object, *names: str) -> tuple[int, ...] | None:
    values = [getattr(module, name, None) for name in names]
    if all(isinstance(v, int) for v in values):
        return tuple(cast(list[int], values))
    return None


def _pidfd_open_syscall(pid: int) -> int:
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    descriptor = int(libc.syscall(_SYS_PIDFD_OPEN, pid, 0))
    if descriptor < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return descriptor


def open_posix_exit_descriptor(
    pid: int, *, allow_linux_syscall_fallback: bool = False
) -> PosixExitDescriptor | None:
    """Open a non-reaping OS exit-notification descriptor for ``pid``."""
    if sys.platform == "win32":
        return None
    if isinstance(pid, bool) or pid <= 0:
        raise ValueError("pid must be positive")

    pidfd_open = getattr(os, "pidfd_open", None)
    if callable(pidfd_open):
        descriptor = pidfd_open(pid, 0)
        if isinstance(descriptor, int):
            return PosixExitDescriptor(
                fd=descriptor, close=lambda: os.close(descriptor)
            )

    kqueue_cls = getattr(select, "kqueue", None)
    kevent_cls = getattr(select, "kevent", None)
    consts = int_attrs(
        select, "KQ_FILTER_PROC", "KQ_EV_ADD", "KQ_EV_ONESHOT", "KQ_NOTE_EXIT"
    )
    if callable(kqueue_cls) and callable(kevent_cls) and consts is not None:
        filter_proc, ev_add, ev_oneshot, note_exit = consts
        queue = cast(_KqueueLike, kqueue_cls())
        try:
            event = kevent_cls(
                pid, filter=filter_proc, flags=ev_add | ev_oneshot, fflags=note_exit
            )
            queue.control([event], 0, 0)
            fd = int(queue.fileno())
        except BaseException:
            with suppress(OSError):
                queue.close()
            raise

        exited = False

        def read_ready() -> bool:
            nonlocal exited
            if exited:
                return True
            if queue.control(None, 1, 0):
                exited = True
                return True
            return False

        return PosixExitDescriptor(fd=fd, close=queue.close, read_ready=read_ready)

    if allow_linux_syscall_fallback and sys.platform == "linux":
        descriptor = _pidfd_open_syscall(pid)
        return PosixExitDescriptor(fd=descriptor, close=lambda: os.close(descriptor))

    return None


__all__ = ["PosixExitDescriptor", "int_attrs", "open_posix_exit_descriptor"]
