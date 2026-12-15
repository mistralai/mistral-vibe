"""Stdlib-only detached POSIX pipe discard helper.

Drains inherited pipe read descriptors via ``selectors.PollSelector`` until EOF
so detached background writers keep running after the shell or Vibe exits
without hitting ``SIGPIPE`` or writing temp files. Imports only the Python
standard library so both frozen entry points and ``python -I -S`` launch fast.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
import os
import selectors
import subprocess
import sys
import threading

FLAG = "--internal-output-discard"
_CHUNK_BYTES = 64 * 1024


class DiscardHandoffError(OSError):
    """Raised when the detached discard helper fails to start."""


@dataclass(frozen=True, slots=True)
class DiscardHandoffResult:
    process: subprocess.Popen[bytes]
    pid: int


def build_discard_command(
    read_fds: Sequence[int],
    *,
    executable: str | None = None,
    frozen: bool | None = None,
) -> list[str]:
    exe = sys.executable if executable is None else executable
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    fd_args = [str(fd) for fd in read_fds]
    if is_frozen:
        return [exe, FLAG, *fd_args]
    return [exe, "-I", "-S", os.path.abspath(__file__), *fd_args]


def launch_discard_helper(
    read_fds: Sequence[int],
    *,
    executable: str | None = None,
    frozen: bool | None = None,
    command_override: Sequence[str] | None = None,
) -> DiscardHandoffResult:
    """Hand ``read_fds`` to a detached discard helper.

    Always closes the parent's copies of ``read_fds`` before returning or
    raising so callers never leak descriptors.
    """
    unique_fds = tuple(dict.fromkeys(read_fds))
    if os.name == "nt":
        _close_all(unique_fds)
        raise DiscardHandoffError("POSIX output discard helper requires POSIX")
    if not unique_fds:
        raise ValueError("read_fds must not be empty")

    try:
        cmd = (
            list(command_override)
            if command_override is not None
            else build_discard_command(unique_fds, executable=executable, frozen=frozen)
        )
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            pass_fds=unique_fds,
            start_new_session=True,
        )
    except OSError as error:
        raise DiscardHandoffError(f"Failed to start discard helper: {error}") from error
    finally:
        _close_all(unique_fds)

    try:
        _start_reaper(proc)
    except RuntimeError as error:
        import logging

        logging.getLogger(__name__).warning(
            "Failed to start POSIX output discard reaper thread (pid=%d): %s",
            proc.pid,
            error,
        )
    return DiscardHandoffResult(process=proc, pid=proc.pid)


def _start_reaper(proc: subprocess.Popen[bytes]) -> None:
    """Reap ``proc`` when it exits without blocking host or event-loop shutdown."""

    def _reap() -> None:
        with suppress(OSError):
            returncode = proc.wait()
            if returncode != 0:
                import logging

                logging.getLogger(__name__).warning(
                    "POSIX output discard helper (pid=%d) exited with status %d",
                    proc.pid,
                    returncode,
                )

    threading.Thread(
        target=_reap, name=f"vibe-output-discard-reap-{proc.pid}", daemon=True
    ).start()


def _close_all(fds: Sequence[int]) -> None:
    for fd in fds:
        with suppress(OSError):
            os.close(fd)


def _parse_helper_args(argv: Sequence[str]) -> list[int]:
    if not argv:
        raise ValueError("Expected at least one <read_fd>")
    return list(dict.fromkeys(int(raw) for raw in argv))


def _drain_chunk_closed(fd: int) -> bool:
    try:
        return not os.read(fd, _CHUNK_BYTES)
    except BlockingIOError:
        return False
    except OSError:
        return True


def _drain_until_eof(sel: selectors.PollSelector, open_fds: list[int]) -> None:
    while open_fds:
        for key, _ in sel.select():
            fd = int(key.fd)
            if _drain_chunk_closed(fd):
                sel.unregister(fd)
                open_fds.remove(fd)
                with suppress(OSError):
                    os.close(fd)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == [FLAG]:
        args = args[1:]
    open_fds = _parse_helper_args(args)
    try:
        with selectors.PollSelector() as sel:
            try:
                for fd in open_fds:
                    os.set_blocking(fd, False)
                    sel.register(fd, selectors.EVENT_READ)
            except OSError:
                return 1
            _drain_until_eof(sel, open_fds)
    finally:
        _close_all(open_fds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "FLAG",
    "DiscardHandoffError",
    "DiscardHandoffResult",
    "build_discard_command",
    "launch_discard_helper",
    "main",
]
