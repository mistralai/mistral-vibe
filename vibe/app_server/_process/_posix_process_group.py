"""Private POSIX process-group primitives for subprocess tree ownership.

Spawns a POSIX subprocess in its own session/process group (``start_new_session=True``),
observes leader exit without reaping using the shared OS exit descriptor
(``pidfd_open`` / ``kqueue``) or ``os.waitid`` ``WNOWAIT`` fallback, and keeps the
leader unreaped through the final ``os.killpg`` so ``pgid == pid`` cannot be
recycled before cleanup completes.

ADR 0001 / ADR 0002 ownership note
(``vibe/docs/adr/0001-architecture-principles.md``,
``vibe/docs/adr/0002-core-engine-and-delivery-surfaces.md``): kept private under
``vibe.app_server._process`` alongside ``_windows_job.py`` rather than reusing
in-vibe ``shell.py``/``async_subprocess.py`` (which rely on asyncio auto-reaping) or
``mistralai_vibe_local_harness``'s synchronous PTY backend (``_processes/_posix.py``),
which lacks async non-reaping exit notification and unreaped-leader PGID ownership.
Scoped to the leader's original POSIX process group; escaped job-control groups are
tracked separately.

Precondition on hosts without ``os.waitid`` (such as macOS Python 3.12): callers
must leave ``PosixProcessGroup`` as the sole reaper of ``pid`` until it reaps so
a ``kqueue`` ``ESRCH`` fallback probe via ``os.kill(pid, 0)`` cannot mistake a
recycled PID for an unreaped zombie.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from functools import partial
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time
from typing import IO, cast

from vibe.app_server._process._posix_exit_descriptor import (
    PosixExitDescriptor,
    int_attrs,
    open_posix_exit_descriptor,
)

_TERM_GRACE_SECONDS = 0.2
_KILL_GRACE_SECONDS = 1.0
_POLL_INTERVAL_SECONDS = 0.02
_POSIX_ONLY_ERROR = "POSIX process group ownership is only available on POSIX"


def _waitid_params() -> tuple[Callable[[int, int, int], object], int, int] | None:
    if sys.platform == "win32":
        return None
    waitid_fn = getattr(os, "waitid", None)
    consts = int_attrs(os, "P_PID", "WEXITED", "WNOWAIT", "WNOHANG")
    if callable(waitid_fn) and consts is not None:
        p_pid, wexited, wnowait, wnohang = consts
        return (
            cast(Callable[[int, int, int], object], waitid_fn),
            p_pid,
            wexited | wnowait | wnohang,
        )
    return None


def _killpg(pgid: int, sig: int) -> None:
    if pgid <= 0:
        return
    killpg_fn = getattr(os, "killpg", None)
    if callable(killpg_fn):
        with suppress(ProcessLookupError, PermissionError):
            killpg_fn(pgid, sig)


class PosixProcessGroup:
    """Exclusively owned POSIX leader kept unreaped until after its final signal."""

    def __init__(
        self, process: subprocess.Popen[bytes], loop: asyncio.AbstractEventLoop
    ) -> None:
        self._init_state(process, loop)
        self._attach_or_cleanup()

    @classmethod
    def _unattached(
        cls, process: subprocess.Popen[bytes], loop: asyncio.AbstractEventLoop
    ) -> PosixProcessGroup:
        instance = cls.__new__(cls)
        instance._init_state(process, loop)
        return instance

    def _init_state(
        self, process: subprocess.Popen[bytes], loop: asyncio.AbstractEventLoop
    ) -> None:
        if sys.platform == "win32":
            raise OSError(_POSIX_ONLY_ERROR)
        if isinstance(process.pid, bool) or process.pid <= 0:
            raise ValueError("pid must be positive")
        self._process = process
        self.pid = process.pid
        self.pgid = process.pid
        self._loop = loop
        self._reaped = False
        self._ownership_lost = False
        self._terminating_count = 0
        self._close_requested = False
        self._watch_closed = False
        self._returncode: int | None = None
        self._exit_detected = asyncio.Event()
        self._exit_changed = asyncio.Event()
        self._exit_watch_error: BaseException | None = None
        self._exit_desc: PosixExitDescriptor | None = None

    def _attach_or_cleanup(self) -> None:
        try:
            self._attach_exit_watch()
        except BaseException:
            self._detach_exit_descriptor()
            raise

    @property
    def is_reaped(self) -> bool:
        return self._reaped

    @property
    def returncode(self) -> int | None:
        return self._returncode

    def _attach_exit_watch(self) -> None:
        try:
            desc = open_posix_exit_descriptor(self.pid)
        except ProcessLookupError:
            self._confirm_unreaped_exit()
            desc = None
        except OSError:
            desc = None

        if desc is not None:
            try:
                self._loop.add_reader(desc.fd, self._on_exit_fd_ready)
            except Exception:
                with suppress(OSError):
                    desc.close()
            else:
                self._exit_desc = desc
                self._poll_exited_unreaped()
                return

        if not self._exit_detected.is_set() and _waitid_params() is None:
            raise RuntimeError("cannot monitor POSIX process exit without reaping")

    def _confirm_unreaped_exit(self) -> None:
        if _waitid_params() is not None:
            self._poll_exited_unreaped()
            return
        # On hosts without os.waitid (e.g. macOS Python 3.12), kqueue ESRCH can
        # mean either an already-exited zombie or lost ownership; kill(pid, 0)
        # succeeds only while the unreaped zombie still occupies pid.
        try:
            os.kill(self.pid, 0)
        except (ProcessLookupError, PermissionError):
            self._mark_ownership_lost()
            raise
        self._mark_exit_detected()

    def _on_exit_fd_ready(self) -> None:
        desc = self._exit_desc
        if desc is None:
            return
        try:
            ready = desc.read_ready()
        except OSError as error:
            self._detach_exit_descriptor()
            if _waitid_params() is None:
                self._exit_watch_error = error
            self._exit_changed.set()
            return
        if ready:
            self._mark_exit_detected()

    def _mark_exit_detected(self) -> None:
        self._exit_detected.set()
        self._exit_changed.set()
        self._detach_exit_descriptor()

    def _mark_ownership_lost(self) -> None:
        self._ownership_lost = True
        if self._process.returncode is None:
            # Disarm Popen.__del__/_cleanup so GC cannot waitpid() a recycled PID;
            # PosixProcessGroup.returncode stays None.
            self._process.returncode = sys.maxsize
        self._close_exit_watch()

    def _close_exit_watch(self) -> None:
        if self._watch_closed:
            return
        self._watch_closed = True
        self._detach_exit_descriptor()
        self._exit_changed.set()

    def _detach_exit_descriptor(self) -> None:
        desc = self._exit_desc
        if desc is None:
            return
        self._exit_desc = None
        with suppress(OSError, RuntimeError):
            self._loop.remove_reader(desc.fd)
        with suppress(OSError):
            desc.close()

    def _poll_exited_unreaped(self) -> bool:
        if self._ownership_lost:
            return False
        if self._exit_detected.is_set() or self._reaped:
            return True
        if self._watch_closed:
            return False
        params = _waitid_params()
        if params is None:
            return False
        waitid_fn, p_pid, flags = params
        try:
            result = waitid_fn(p_pid, self.pid, flags)
        except ChildProcessError:
            self._mark_ownership_lost()
            raise
        if result is not None:
            self._mark_exit_detected()
            return True
        return False

    async def _wait_for_exit_change(self, deadline: float | None) -> None:
        if deadline is None:
            await self._exit_changed.wait()
            return
        remaining = max(deadline - time.monotonic(), 0.0)
        with suppress(TimeoutError):
            await asyncio.wait_for(self._exit_changed.wait(), timeout=remaining)

    async def _wait_for_leader_exit(
        self, timeout_seconds: float | None = None, *, raise_watch_error: bool = True
    ) -> bool:
        if self._poll_exited_unreaped():
            return True
        if self._watch_closed:
            return False
        deadline = (
            None
            if timeout_seconds is None
            else time.monotonic() + max(timeout_seconds, 0.0)
        )
        if self._exit_desc is not None:
            await self._wait_for_exit_change(deadline)
            if self._poll_exited_unreaped():
                return True
            if self._watch_closed or self._exit_desc is not None:
                return False
        if self._exit_watch_error is not None:
            if raise_watch_error:
                raise self._exit_watch_error
            return False
        return await self._poll_waitid_until_exit(deadline)

    async def _poll_waitid_until_exit(self, deadline: float | None) -> bool:
        if _waitid_params() is None:
            return False
        while not self._watch_closed and not self._poll_exited_unreaped():
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                sleep_for = min(_POLL_INTERVAL_SECONDS, remaining)
            else:
                sleep_for = _POLL_INTERVAL_SECONDS
            self._exit_changed.clear()
            if self._watch_closed:
                return False
            with suppress(TimeoutError):
                await asyncio.wait_for(self._exit_changed.wait(), timeout=sleep_for)
        return self._exit_detected.is_set() or self._reaped

    def has_exited_unreaped(self) -> bool:
        """Return whether the leader has already exited without reaping it."""
        if self._exit_detected.is_set() or self._reaped:
            return True
        if self._exit_desc is not None:
            with selectors.PollSelector() as sel:
                sel.register(self._exit_desc.fd, selectors.EVENT_READ)
                if sel.select(timeout=0):
                    self._on_exit_fd_ready()
        return self._poll_exited_unreaped()

    async def wait(self) -> None:
        """Wait for the leader to exit without reaping it yet.

        Call ``release_on_exit()`` or ``close()`` to reap the exited leader and
        inspect ``returncode`` for its exit status.
        """
        if not await self._wait_for_leader_exit():
            raise RuntimeError("POSIX exit watcher closed before leader exited")

    def _signal_group(self, sig: int) -> None:
        if not self._reaped and not self._ownership_lost:
            _killpg(self.pgid, sig)

    def _can_reap_blocking(self) -> bool:
        return self._exit_detected.is_set() and not self._ownership_lost

    def _closed_leader_still_alive(self) -> bool:
        if not self._watch_closed or (params := _waitid_params()) is None:
            return False
        waitid_fn, p_pid, flags = params
        try:
            return waitid_fn(p_pid, self.pid, flags) is None
        except ChildProcessError:
            self._mark_ownership_lost()
            return False

    def _group_has_live_members(self) -> bool:
        if self._reaped or self._ownership_lost:
            return False
        if (
            not self._watch_closed
            and self._exit_watch_error is None
            and not self._poll_exited_unreaped()
        ) or self._closed_leader_still_alive():
            return True
        if self._ownership_lost or not callable(
            killpg_fn := getattr(os, "killpg", None)
        ):
            return False
        try:
            killpg_fn(self.pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # Darwin/BSD raises EPERM once only the zombie leader remains in the group.
            return sys.platform != "darwin"
        return True

    async def _wait_until_group_drained(self, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + max(timeout_seconds, 0.0)
        while self._group_has_live_members():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if (
                not self._watch_closed
                and self._exit_watch_error is None
                and not self._exit_detected.is_set()
            ):
                await self._wait_for_leader_exit(remaining, raise_watch_error=False)
            else:
                await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, remaining))
        return True

    async def _wait_closed_leader_exit(self, timeout_seconds: float) -> bool:
        deadline, params = (
            time.monotonic() + max(timeout_seconds, 0.0),
            _waitid_params(),
        )
        while not self._ownership_lost:
            if params is not None:
                waitid_fn, p_pid, flags = params
                try:
                    if waitid_fn(p_pid, self.pid, flags) is not None:
                        return True
                except ChildProcessError:
                    self._mark_ownership_lost()
                    return False
            if (remaining := deadline - time.monotonic()) <= 0:
                return False
            await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, remaining))
        return False

    async def _force_kill_passes(self, half_kill: float) -> bool:
        drained = False
        for pass_idx in range(2):
            if self._reaped or self._ownership_lost:
                return drained
            self._signal_group(signal.SIGKILL)
            if sys.platform == "darwin":
                drained = await self._wait_until_group_drained(half_kill)
                if drained or self._ownership_lost:
                    return drained
                continue
            exited = (
                await self._wait_closed_leader_exit(half_kill)
                if self._watch_closed
                else await self._wait_for_leader_exit(
                    half_kill, raise_watch_error=False
                )
            )
            if self._ownership_lost:
                return False
            if pass_idx == 0:
                await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, half_kill))
            else:
                drained = exited
        return drained

    async def terminate(
        self,
        *,
        timeout_seconds: float = _KILL_GRACE_SECONDS,
        term_grace_seconds: float = _TERM_GRACE_SECONDS,
        force: bool = False,
    ) -> bool:
        """Stop the owned process group while keeping the leader unreaped until after
        the final signal.

        On Darwin, returns ``True`` once the leader is reaped and the group reports no
        live members; if members remain past ``timeout_seconds`` without a deferred
        ``close()``, leaves the leader unreaped so the caller can retry ``terminate()``
        before calling ``close()``. On non-Darwin POSIX (such as Linux), a zombie
        leader keeps ``killpg(pgid, 0)`` succeeding without ``/proc`` inspection, so
        this runs a two-pass ``SIGKILL`` and returns ``True`` once the leader is reaped.
        """
        if sys.platform == "win32" or self._reaped:
            return True
        if self._ownership_lost:
            return False
        drained = False
        interrupted = False
        self._terminating_count += 1
        try:
            if not force:
                self._signal_group(signal.SIGTERM)
                drained = await self._wait_until_group_drained(term_grace_seconds)
            if not drained and not self._ownership_lost:
                drained = await self._force_kill_passes(timeout_seconds / 2)
        except BaseException as error:
            if isinstance(error, ChildProcessError) and self._ownership_lost:
                drained = False
            else:
                interrupted = True
                self._signal_group(signal.SIGKILL)
                raise
        finally:
            self._terminating_count -= 1
            if self._terminating_count == 0:
                close_requested = self._close_requested
                self._close_requested = False
                if close_requested or (
                    not interrupted and (drained or sys.platform != "darwin")
                ):
                    self._reap_once(blocking=self._can_reap_blocking())
                if close_requested and not self._reaped:
                    self._close_exit_watch()
        return (
            not self._ownership_lost
            and self._reaped
            and (drained or sys.platform != "darwin")
        )

    def _reap_once(self, *, blocking: bool) -> int | None:
        if self._reaped:
            return self._returncode
        if self._ownership_lost:
            return None
        rc = self._process.wait() if blocking else self._process.poll()
        if rc is None:
            return None
        self._returncode = rc
        self._reaped = True
        self._mark_exit_detected()
        return rc

    def close(self) -> bool:
        if self._reaped:
            return True
        if self._ownership_lost:
            self._close_exit_watch()
            return False
        if self._terminating_count > 0:
            self._close_requested = True
            return False
        self._reap_once(blocking=self._can_reap_blocking())
        if not self._reaped:
            self._close_exit_watch()
        return self._reaped

    def release_on_exit(self) -> bool:
        """Reap after ordinary exit without sending any group termination signal."""
        return self.close()


async def _abort_unwatched_posix_process(process: subprocess.Popen[bytes]) -> None:
    """Terminate and non-blockingly reap a POSIX leader when watcher setup fails."""
    reap_cancelled = False
    if sys.platform != "win32":
        _killpg(process.pid, signal.SIGKILL)
    deadline = time.monotonic() + _KILL_GRACE_SECONDS
    while process.poll() is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, remaining))
        except asyncio.CancelledError:
            reap_cancelled = True
    if reap_cancelled:
        raise asyncio.CancelledError


async def spawn_posix_process_group(
    command: str | Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    stdin: int | IO[bytes] | None = subprocess.DEVNULL,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> PosixProcessGroup:
    """Spawn a POSIX subprocess in its own process group with non-reaping exit watch.

    To capture or redirect child I/O, pass your own file descriptors or binary streams.
    You stay responsible for closing them. You can also inherit the parent's streams
    with None, connect them to /dev/null with subprocess.DEVNULL, or merge stderr into
    stdout with subprocess.STDOUT. Passing subprocess.PIPE raises ValueError before
    spawning because PosixProcessGroup does not expose stream handles, so you could not
    read, write, or close those pipes.
    """
    if sys.platform == "win32":
        raise OSError(_POSIX_ONLY_ERROR)
    if any(stream == subprocess.PIPE for stream in (stdin, stdout, stderr)):
        raise ValueError("spawn_posix_process_group does not support subprocess.PIPE")
    active_loop = loop or asyncio.get_running_loop()
    popen_future = active_loop.run_in_executor(
        None,
        partial(
            subprocess.Popen,
            command,
            shell=isinstance(command, str),
            cwd=cwd,
            env=None if env is None else dict(env),
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        ),
    )
    cancelled = False
    while True:
        try:
            process = await asyncio.shield(popen_future)
            break
        except asyncio.CancelledError:
            if popen_future.cancelled():
                raise
            cancelled = True
        except BaseException:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
    if cancelled:
        await _abort_unwatched_posix_process(process)
        raise asyncio.CancelledError
    managed: PosixProcessGroup | None = None
    try:
        managed = PosixProcessGroup._unattached(process, active_loop)
        managed._attach_or_cleanup()
        return managed
    except BaseException:
        if managed is None or not managed._ownership_lost:
            await _abort_unwatched_posix_process(process)
        raise


__all__ = ["PosixProcessGroup", "spawn_posix_process_group"]
