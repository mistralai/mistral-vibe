from __future__ import annotations

import asyncio
import atexit
from collections.abc import Callable, Mapping, Sequence
import concurrent.futures
import contextlib
from dataclasses import dataclass, field
import errno
import logging
import os
from pathlib import Path
import queue
import select
import shutil
import signal
import stat
import sys
import threading
import time
from typing import Literal, Protocol, cast

if sys.platform != "win32":
    import fcntl

logger = logging.getLogger(__name__)

_STDERR_FD = 2
_MIN_PIPE_FD = 3
_SYS_PIDFD_OPEN = 434
_CAPTURE_CHUNK_BYTES = 65536
_POSIX_SHELL_WRAPPER = 'cd -- "$1" || exit 126; shift; exec "$0" -c -- "$1"'
_POSIX_CWD_EXEC_WRAPPER = 'cd -- "$1" || exit 126; shift; exec "$@"'
POSIX_RESTORE_SIGNAL_NAMES: tuple[str, ...] = ("SIGPIPE", "SIGXFSZ")

ExecutorConcern = Literal["spawn", "reap", "captured"]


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


class _Poller(Protocol):
    def register(self, fd: int, eventmask: int = ..., /) -> None: ...
    def unregister(self, fd: int, /) -> None: ...
    def poll(self, timeout: float | None = ..., /) -> list[tuple[int, int]]: ...


@dataclass(frozen=True, slots=True)
class PosixExitDescriptor:
    fd: int
    close: Callable[[], None]
    read_ready: Callable[[], bool] = _always_ready


@dataclass(frozen=True, slots=True)
class ExecutorQueueSnapshot:
    concern: ExecutorConcern
    max_workers: int
    active: int
    queued: int
    peak_queued: int
    max_queue: int = 0
    rejected: int = 0


@dataclass(frozen=True, slots=True)
class SpawnedPipes:
    pid: int
    stdin_write_fd: int | None
    stdout_read_fd: int
    stderr_read_fd: int | None


_refused_lock = threading.Lock()
_posix_spawn_refused = False
_posix_spawn_setsid_unavailable = False

_stuck_reap_lock = threading.Lock()
_stuck_reap_count = 0

_fd_scan_lock = threading.Lock()
_fd_scan_unavailable_logged = False


def stuck_reap_count() -> int:
    return _stuck_reap_count


def reset_stuck_reap_count() -> None:
    global _stuck_reap_count
    with _stuck_reap_lock:
        _stuck_reap_count = 0


def _mark_stuck_reap(pid: int, hard_cap_s: float) -> None:
    global _stuck_reap_count
    with _stuck_reap_lock:
        _stuck_reap_count += 1
    logger.error(
        "gave up waiting for pid %d to exit after %.1fs (likely an uninterruptible "
        "D-state child); released the reap worker, the process may still be running",
        pid,
        hard_cap_s,
    )


class PosixSpawnBackpressureError(RuntimeError):
    def __init__(self, concern: ExecutorConcern, queued: int, max_queue: int) -> None:
        super().__init__(
            f"posix_{concern} executor queue is full ({queued} >= {max_queue}); "
            "shedding load instead of queuing unbounded work"
        )
        self.concern = concern
        self.queued = queued
        self.max_queue = max_queue


class PosixReapStatusUnknownError(RuntimeError):
    def __init__(self, pid: int) -> None:
        super().__init__(
            f"pid {pid} finished producing output but its exit status could not "
            "be determined (already reaped elsewhere, or the reap hit its hard "
            "cap); refusing to report a fabricated exit code"
        )
        self.pid = pid


def posix_spawn_refused() -> bool:
    return _posix_spawn_refused


def mark_posix_spawn_refused(reason: BaseException | str) -> None:
    global _posix_spawn_refused
    should_log = False
    with _refused_lock:
        if not _posix_spawn_refused:
            _posix_spawn_refused = True
            should_log = True
    if should_log:
        logger.warning(
            "os.posix_spawn refused (%s); falling back to fork-based subprocess spawning for this process",
            reason,
        )


def reset_posix_spawn_refused() -> None:
    global \
        _posix_spawn_refused, \
        _posix_spawn_setsid_unavailable, \
        _fd_scan_unavailable_logged
    with _refused_lock:
        _posix_spawn_refused = False
        _posix_spawn_setsid_unavailable = False
    with _fd_scan_lock:
        _fd_scan_unavailable_logged = False
    reset_stuck_reap_count()


def posix_shell_executable() -> str:
    return "/system/bin/sh" if hasattr(sys, "getandroidapilevel") else "/bin/sh"


def posix_spawn_usable(executable: str | None = None) -> bool:
    if sys.platform == "win32" or _posix_spawn_refused:
        return False
    if not hasattr(os, "posix_spawn"):
        return False
    if executable is not None and not os.access(executable, os.X_OK):
        return False
    return True


def posix_restore_signals() -> list[int]:
    return [
        int(sig)
        for name in POSIX_RESTORE_SIGNAL_NAMES
        if (sig := getattr(signal, name, None)) is not None
    ]


def posix_shell_wrapper_argv(shell: str, cwd: str, command: str) -> list[str]:
    return [shell, "-c", _POSIX_SHELL_WRAPPER, shell, cwd, command]


def posix_cwd_exec_argv(
    shell: str, cwd: str, executable: str, trailing_args: Sequence[str]
) -> list[str]:
    return [
        shell,
        "-c",
        _POSIX_CWD_EXEC_WRAPPER,
        shell,
        cwd,
        executable,
        *trailing_args,
    ]


@dataclass(frozen=True)
class PosixSpawnExecutorLimits:
    spawn_worker_cap: int = 16
    reap_worker_cap: int = 32
    captured_worker_cap: int = 16
    reap_overflow_worker_cap: int = 4
    queue_cap_multiplier: int = 4
    reap_hard_cap_s: float = 300.0


DEFAULT_POSIX_SPAWN_EXECUTOR_LIMITS = PosixSpawnExecutorLimits()


def _default_worker_count(cap: int) -> int:
    cpus = os.cpu_count() or 4
    return max(1, min(cap, cpus * 2))


def _default_queue_cap(
    max_workers: int,
    *,
    multiplier: int = DEFAULT_POSIX_SPAWN_EXECUTOR_LIMITS.queue_cap_multiplier,
) -> int:
    return max_workers * multiplier


class _DaemonThreadPoolExecutor:
    def __init__(
        self,
        max_workers: int,
        thread_name_prefix: str,
        *,
        on_dequeue: Callable[[], None] | None = None,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
        self._queue: queue.SimpleQueue[
            tuple[
                concurrent.futures.Future[object],
                Callable[..., object],
                tuple[object, ...],
            ]
            | None
        ] = queue.SimpleQueue()
        self._on_dequeue = on_dequeue
        self._shutdown_lock = threading.Lock()
        self._is_shutdown = False
        self._threads: list[threading.Thread] = []
        for index in range(max_workers):
            thread = threading.Thread(
                target=self._worker, name=f"{thread_name_prefix}_{index}", daemon=True
            )
            thread.start()
            self._threads.append(thread)

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            future, fn, args = item
            del item
            if self._on_dequeue is not None:
                self._on_dequeue()
            if not future.set_running_or_notify_cancel():
                del future, fn, args
                continue
            try:
                result = fn(*args)
            except BaseException as exc:
                future.set_exception(exc)
                del future, fn, args
            else:
                future.set_result(result)
                del future, fn, args, result

    def submit[T](
        self, fn: Callable[..., T], *args: object
    ) -> concurrent.futures.Future[T]:
        with self._shutdown_lock:
            if self._is_shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            future: concurrent.futures.Future[T] = concurrent.futures.Future()
            self._queue.put((future, fn, args))  # type: ignore[arg-type]
        return future

    def shutdown(self, *, wait: bool = False) -> None:
        with self._shutdown_lock:
            if self._is_shutdown:
                return
            self._is_shutdown = True
        for _ in self._threads:
            self._queue.put(None)
        if wait:
            for thread in self._threads:
                thread.join()


class _TrackedExecutor:
    def __init__(
        self,
        concern: ExecutorConcern,
        max_workers: int,
        *,
        max_queue: int | None = None,
        queue_cap_multiplier: int = DEFAULT_POSIX_SPAWN_EXECUTOR_LIMITS.queue_cap_multiplier,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
        self.concern: ExecutorConcern = concern
        self.max_workers = max_workers
        self.max_queue = (
            max_queue
            if max_queue is not None
            else _default_queue_cap(max_workers, multiplier=queue_cap_multiplier)
        )
        self._lock = threading.Lock()
        self._pending = 0
        self._active = 0
        self._peak_queued = 0
        self._rejected = 0
        self._pool = _DaemonThreadPoolExecutor(
            max_workers, f"vibe-posix-{concern}", on_dequeue=self._on_dequeue
        )

    def _on_dequeue(self) -> None:
        with self._lock:
            self._pending = max(0, self._pending - 1)

    def submit[T](
        self, fn: Callable[..., T], *args: object
    ) -> concurrent.futures.Future[T]:
        rejected = 0
        with self._lock:
            if self._pending >= self.max_queue:
                self._rejected += 1
                rejected = self._rejected
                raise_error = PosixSpawnBackpressureError(
                    self.concern, self._pending, self.max_queue
                )
            else:
                raise_error = None
                self._pending += 1
                self._peak_queued = max(self._peak_queued, self._pending)
        if raise_error is not None:
            logger.warning(
                "posix_%s executor shed load: queue depth %d >= cap %d (rejected=%d)",
                self.concern,
                raise_error.queued,
                raise_error.max_queue,
                rejected,
            )
            raise raise_error

        def _wrapped() -> T:
            with self._lock:
                self._active += 1
            try:
                return fn(*args)
            finally:
                with self._lock:
                    self._active -= 1

        try:
            return self._pool.submit(_wrapped)
        except BaseException:
            with self._lock:
                self._pending = max(0, self._pending - 1)
            raise

    def snapshot(self) -> ExecutorQueueSnapshot:
        with self._lock:
            return ExecutorQueueSnapshot(
                concern=self.concern,
                max_workers=self.max_workers,
                active=self._active,
                queued=self._pending,
                peak_queued=self._peak_queued,
                max_queue=self.max_queue,
                rejected=self._rejected,
            )

    def shutdown(self, *, wait: bool = False) -> None:
        self._pool.shutdown(wait=wait)


class PosixSpawnExecutors:
    def __init__(
        self,
        *,
        spawn_workers: int | None = None,
        reap_workers: int | None = None,
        captured_workers: int | None = None,
        spawn_max_queue: int | None = None,
        reap_max_queue: int | None = None,
        captured_max_queue: int | None = None,
        limits: PosixSpawnExecutorLimits = DEFAULT_POSIX_SPAWN_EXECUTOR_LIMITS,
    ) -> None:
        self.limits = limits
        self._executors: dict[ExecutorConcern, _TrackedExecutor] = {
            "spawn": _TrackedExecutor(
                "spawn",
                spawn_workers
                if spawn_workers is not None
                else _default_worker_count(limits.spawn_worker_cap),
                max_queue=spawn_max_queue,
                queue_cap_multiplier=limits.queue_cap_multiplier,
            ),
            "reap": _TrackedExecutor(
                "reap",
                reap_workers
                if reap_workers is not None
                else _default_worker_count(limits.reap_worker_cap),
                max_queue=reap_max_queue,
                queue_cap_multiplier=limits.queue_cap_multiplier,
            ),
            "captured": _TrackedExecutor(
                "captured",
                captured_workers
                if captured_workers is not None
                else _default_worker_count(limits.captured_worker_cap),
                max_queue=captured_max_queue,
                queue_cap_multiplier=limits.queue_cap_multiplier,
            ),
        }
        self._reap_overflow = _DaemonThreadPoolExecutor(
            _default_worker_count(limits.reap_overflow_worker_cap),
            "vibe-posix-reap-overflow",
        )

    def get(self, concern: ExecutorConcern) -> _TrackedExecutor:
        return self._executors[concern]

    def submit_reap_overflow[T](
        self, fn: Callable[..., T], *args: object
    ) -> concurrent.futures.Future[T]:
        return self._reap_overflow.submit(fn, *args)

    def snapshots(self) -> dict[ExecutorConcern, ExecutorQueueSnapshot]:
        return {
            concern: executor.snapshot()
            for concern, executor in self._executors.items()
        }

    def shutdown(self, *, wait: bool = False) -> None:
        for executor in self._executors.values():
            executor.shutdown(wait=wait)
        self._reap_overflow.shutdown(wait=wait)


_executors_lock = threading.Lock()
_executors: PosixSpawnExecutors | None = None
_executors_exiting = False
_exit_hook_registered = False


class PosixSpawnExecutorsExitingError(RuntimeError):
    pass


def _ensure_exit_hook_registered() -> None:
    global _exit_hook_registered
    if _exit_hook_registered:
        return
    _exit_hook_registered = True
    atexit.register(_shutdown_executors_at_exit)


def _get_executors() -> PosixSpawnExecutors:
    global _executors
    if _executors is not None:
        return _executors
    with _executors_lock:
        if _executors_exiting:
            raise PosixSpawnExecutorsExitingError
        if _executors is None:
            _executors = PosixSpawnExecutors()
            _ensure_exit_hook_registered()
        return _executors


def _shutdown_executors_at_exit() -> None:
    global _executors, _executors_exiting
    with _executors_lock:
        _executors_exiting = True
        current = _executors
        _executors = None
    if current is not None:
        current.shutdown(wait=False)


def configure_executors(
    *,
    spawn_workers: int | None = None,
    reap_workers: int | None = None,
    captured_workers: int | None = None,
    spawn_max_queue: int | None = None,
    reap_max_queue: int | None = None,
    captured_max_queue: int | None = None,
    limits: PosixSpawnExecutorLimits = DEFAULT_POSIX_SPAWN_EXECUTOR_LIMITS,
) -> PosixSpawnExecutors:
    global _executors, _executors_exiting
    replacement = PosixSpawnExecutors(
        spawn_workers=spawn_workers,
        reap_workers=reap_workers,
        captured_workers=captured_workers,
        spawn_max_queue=spawn_max_queue,
        reap_max_queue=reap_max_queue,
        captured_max_queue=captured_max_queue,
        limits=limits,
    )
    with _executors_lock:
        previous = _executors
        _executors = replacement
        _executors_exiting = False
        _ensure_exit_hook_registered()
    if previous is not None:
        previous.shutdown(wait=False)
    return replacement


def reset_executors() -> None:
    global _executors, _executors_exiting
    with _executors_lock:
        previous = _executors
        _executors = None
        _executors_exiting = False
    if previous is not None:
        previous.shutdown(wait=False)


def _active_reap_hard_cap_s() -> float:
    with _executors_lock:
        current = _executors
    if current is None:
        return DEFAULT_POSIX_SPAWN_EXECUTOR_LIMITS.reap_hard_cap_s
    return current.limits.reap_hard_cap_s


def executor_snapshots() -> dict[ExecutorConcern, ExecutorQueueSnapshot]:
    with _executors_lock:
        current = _executors
    if current is None:
        limits = DEFAULT_POSIX_SPAWN_EXECUTOR_LIMITS
        concern_caps: tuple[tuple[ExecutorConcern, int], ...] = (
            ("spawn", limits.spawn_worker_cap),
            ("reap", limits.reap_worker_cap),
            ("captured", limits.captured_worker_cap),
        )
        return {
            concern: ExecutorQueueSnapshot(
                concern,
                _default_worker_count(cap),
                0,
                0,
                0,
                _default_queue_cap(_default_worker_count(cap)),
                0,
            )
            for concern, cap in concern_caps
        }
    return current.snapshots()


def executor_queue_depths() -> dict[ExecutorConcern, int]:
    return {concern: snap.queued for concern, snap in executor_snapshots().items()}


def executor_peak_queue_depths() -> dict[ExecutorConcern, int]:
    return {concern: snap.peak_queued for concern, snap in executor_snapshots().items()}


def executor_rejected_counts() -> dict[ExecutorConcern, int]:
    return {concern: snap.rejected for concern, snap in executor_snapshots().items()}


def submit_to_executor[T](
    concern: ExecutorConcern, fn: Callable[..., T], *args: object
) -> concurrent.futures.Future[T]:
    executors = _get_executors()
    try:
        return executors.get(concern).submit(fn, *args)
    except RuntimeError as error:
        if isinstance(error, PosixSpawnBackpressureError):
            raise
        return _get_executors().get(concern).submit(fn, *args)


def submit_reap_overflow[T](
    fn: Callable[..., T], *args: object
) -> concurrent.futures.Future[T]:
    executors = _get_executors()
    try:
        return executors.submit_reap_overflow(fn, *args)
    except RuntimeError:
        return _get_executors().submit_reap_overflow(fn, *args)


async def run_in_executor[T](
    concern: ExecutorConcern,
    fn: Callable[..., T],
    *args: object,
    loop: asyncio.AbstractEventLoop | None = None,
) -> T:
    active_loop = loop if loop is not None else asyncio.get_running_loop()
    cf_future = submit_to_executor(concern, fn, *args)
    return await asyncio.wrap_future(cf_future, loop=active_loop)


async def run_cancellable_in_executor[T](
    concern: ExecutorConcern,
    fn: Callable[..., T],
    *args: object,
    cancel_event: threading.Event,
    on_late_result: Callable[[T], None] | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> T:
    active_loop = loop if loop is not None else asyncio.get_running_loop()
    cf_future = submit_to_executor(concern, fn, *args)
    aio_future = asyncio.wrap_future(cf_future, loop=active_loop)
    try:
        return await asyncio.shield(aio_future)
    except asyncio.CancelledError:
        cancel_event.set()
        if not cf_future.cancel() and on_late_result is not None:

            def _cleanup(done: concurrent.futures.Future[T]) -> None:
                if done.cancelled():
                    return
                try:
                    value = done.result()
                except BaseException:
                    return
                on_late_result(value)

            cf_future.add_done_callback(_cleanup)
        raise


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
            with contextlib.suppress(OSError):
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


def move_fd_above_stdio(fd: int) -> int:
    if fd >= _MIN_PIPE_FD:
        return fd
    if sys.platform == "win32":
        return fd
    new_fd = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, _MIN_PIPE_FD)
    os.close(fd)
    return new_fd


def open_stdio_pipe() -> tuple[int, int]:
    read_fd, write_fd = os.pipe()
    try:
        read_fd = move_fd_above_stdio(read_fd)
        write_fd = move_fd_above_stdio(write_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(read_fd)
        with contextlib.suppress(OSError):
            os.close(write_fd)
        raise
    return read_fd, write_fd


def open_fds_above_stdio(exclude: set[int]) -> list[int]:
    global _fd_scan_unavailable_logged
    for directory in ("/dev/fd", "/proc/self/fd"):
        try:
            entries = os.listdir(directory)
        except OSError:
            continue
        fds: list[int] = []
        for name in entries:
            if not name.isdigit():
                continue
            fd = int(name)
            if fd <= _STDERR_FD or fd in exclude:
                continue
            try:
                if os.get_inheritable(fd):
                    fds.append(fd)
            except OSError:
                continue
        return fds
    with _fd_scan_lock:
        should_log = not _fd_scan_unavailable_logged
        _fd_scan_unavailable_logged = True
    if should_log:
        logger.warning(
            "neither /dev/fd nor /proc/self/fd is listable; inherited file "
            "descriptors above stdio will not be closed in spawned children"
        )
    return []


def build_posix_file_actions(
    dup_actions: Sequence[tuple[int, int]], exclude_fds: set[int]
) -> list[tuple[int, ...]]:
    dup2_op = int(os.POSIX_SPAWN_DUP2)
    close_op = int(os.POSIX_SPAWN_CLOSE)
    actions: list[tuple[int, ...]] = [
        (dup2_op, src_fd, dst_fd) for src_fd, dst_fd in dup_actions
    ]
    for fd in open_fds_above_stdio(exclude_fds):
        actions.append((close_op, fd))
    return actions


def validate_posix_cwd(cwd: str) -> str:
    info = os.stat(cwd)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), cwd)
    if not os.access(cwd, os.X_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), cwd)
    if ".." in Path(cwd).parts:
        return os.path.realpath(cwd)
    return cwd


def kill_process_group(pid: int) -> None:
    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", None)
    if not callable(killpg) or sigkill is None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        killpg(pid, sigkill)


def reap_process_blocking(
    pid: int, *, hard_cap_s: float = DEFAULT_POSIX_SPAWN_EXECUTOR_LIMITS.reap_hard_cap_s
) -> int | None:
    deadline = time.monotonic() + hard_cap_s
    step = 0.01
    while True:
        try:
            waited_pid, status = os.waitpid(pid, os.WNOHANG)
        except InterruptedError:
            continue
        except ChildProcessError:
            return None
        if waited_pid == pid:
            return os.waitstatus_to_exitcode(status)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _mark_stuck_reap(pid, hard_cap_s)
            return None
        time.sleep(min(step, remaining))
        step = min(step * 2.0, 0.5)


def try_reap_process(pid: int) -> int | None:
    try:
        waited_pid, status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return None
    if waited_pid == 0:
        return None
    return os.waitstatus_to_exitcode(status)


def wait_exit_fallback(
    cancel_event: threading.Event,
    try_reap: Callable[[], int | None],
    *,
    poll_interval_s: float = 0.01,
) -> int | None:
    step = poll_interval_s
    while not cancel_event.is_set():
        code = try_reap()
        if code is not None:
            return code
        if cancel_event.wait(step):
            return None
        step = min(step * 2.0, 0.05)
    return None


def _close_fds_quietly(fds: Sequence[int]) -> None:
    for fd in fds:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _invoke_posix_spawn(
    executable: str,
    argv: Sequence[str],
    env: Mapping[str, str],
    file_actions: Sequence[tuple[int, ...]],
) -> int:
    global _posix_spawn_setsid_unavailable
    if sys.platform == "win32":
        raise NotImplementedError("os.posix_spawn unavailable on win32")
    posix_spawn = os.posix_spawn
    restore = posix_restore_signals()
    env_dict = dict(env)
    argv_list = list(argv)
    if not _posix_spawn_setsid_unavailable:
        try:
            return int(
                posix_spawn(
                    executable,
                    argv_list,
                    env_dict,
                    file_actions=file_actions,
                    setsigmask=(),
                    setsigdef=restore,
                    setsid=True,
                )
            )
        except NotImplementedError:
            with _refused_lock:
                _posix_spawn_setsid_unavailable = True
        except OSError as error:
            if error.errno == errno.ENOSYS:
                mark_posix_spawn_refused(error)
                raise NotImplementedError("os.posix_spawn returned ENOSYS") from error
            raise
    try:
        return int(
            posix_spawn(
                executable,
                argv_list,
                env_dict,
                file_actions=file_actions,
                setsigmask=(),
                setsigdef=restore,
                setpgroup=0,
            )
        )
    except OSError as error:
        if error.errno == errno.ENOSYS:
            mark_posix_spawn_refused(error)
            raise NotImplementedError("os.posix_spawn returned ENOSYS") from error
        raise
    except NotImplementedError as error:
        mark_posix_spawn_refused(error)
        raise


def _spawn_in_cwd(
    executable: str,
    argv: Sequence[str],
    env: Mapping[str, str],
    file_actions: Sequence[tuple[int, ...]],
    cwd: str | None,
) -> int:
    if cwd is None:
        return _invoke_posix_spawn(executable, argv, env, file_actions)
    shell = posix_shell_executable()
    wrapper_argv = posix_cwd_exec_argv(shell, cwd, executable, argv[1:])
    return _invoke_posix_spawn(shell, wrapper_argv, env, file_actions)


def posix_spawn_with_pipes(
    executable: str,
    argv: Sequence[str],
    env: Mapping[str, str],
    *,
    cwd: str | None = None,
    open_stdin: bool = True,
    capture_stderr: bool = True,
    cancel_event: threading.Event | None = None,
) -> SpawnedPipes | None:
    if sys.platform == "win32" or not posix_spawn_usable():
        raise NotImplementedError("os.posix_spawn unavailable")
    if not os.access(executable, os.X_OK):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), executable)
    if cancel_event is not None and cancel_event.is_set():
        return None
    if cwd is not None:
        cwd = validate_posix_cwd(cwd)

    stdin_r = stdin_w = stdout_r = stdout_w = stderr_r = stderr_w = -1
    devnull_fd = -1
    try:
        stdin_r, stdin_w = open_stdio_pipe()
        stdout_r, stdout_w = open_stdio_pipe()
        if capture_stderr:
            stderr_r, stderr_w = open_stdio_pipe()
            stderr_target = stderr_w
        else:
            devnull_fd = move_fd_above_stdio(os.open(os.devnull, os.O_WRONLY))
            stderr_target = devnull_fd

        if not open_stdin:
            os.close(stdin_w)
            stdin_w = -1

        owned = {
            fd
            for fd in (
                stdin_r,
                stdin_w,
                stdout_r,
                stdout_w,
                stderr_r,
                stderr_w,
                devnull_fd,
            )
            if fd >= 0
        }
        dup_actions = [(stdin_r, 0), (stdout_w, 1), (stderr_target, 2)]
        pid = -1
        for attempt in range(2):
            if cancel_event is not None and cancel_event.is_set():
                _close_fds_quietly([
                    stdin_r,
                    stdin_w,
                    stdout_r,
                    stdout_w,
                    stderr_r,
                    stderr_w,
                    devnull_fd,
                ])
                return None
            file_actions = build_posix_file_actions(dup_actions, owned)
            try:
                pid = _spawn_in_cwd(executable, argv, env, file_actions, cwd)
                break
            except OSError as error:
                if error.errno != errno.EBADF or attempt:
                    raise

        _close_fds_quietly([stdin_r, stdout_w, stderr_w, devnull_fd])
        stdin_r = stdout_w = stderr_w = devnull_fd = -1

        if cancel_event is not None and cancel_event.is_set():
            _close_fds_quietly([stdin_w, stdout_r, stderr_r])
            kill_process_group(pid)
            _reap_pid_async(pid)
            return None

        for fd in (stdin_w, stdout_r, stderr_r):
            if fd >= 0:
                os.set_blocking(fd, False)

        result = SpawnedPipes(
            pid=pid,
            stdin_write_fd=stdin_w if stdin_w >= 0 else None,
            stdout_read_fd=stdout_r,
            stderr_read_fd=stderr_r if stderr_r >= 0 else None,
        )
        stdin_w = stdout_r = stderr_r = -1
        return result
    except BaseException:
        _close_fds_quietly([
            stdin_r,
            stdin_w,
            stdout_r,
            stdout_w,
            stderr_r,
            stderr_w,
            devnull_fd,
        ])
        raise


def _kqueue_peek_exited(pid: int) -> bool | None:
    kqueue_cls = getattr(select, "kqueue", None)
    kevent_cls = getattr(select, "kevent", None)
    consts = int_attrs(
        select, "KQ_FILTER_PROC", "KQ_EV_ADD", "KQ_EV_ONESHOT", "KQ_NOTE_EXIT"
    )
    if not (callable(kqueue_cls) and callable(kevent_cls) and consts is not None):
        return None
    filter_proc, ev_add, ev_oneshot, note_exit = consts
    queue = cast(_KqueueLike, kqueue_cls())
    try:
        event = kevent_cls(
            pid, filter=filter_proc, flags=ev_add | ev_oneshot, fflags=note_exit
        )
        try:
            queue.control([event], 0, 0)
        except ProcessLookupError:
            return True
        return bool(queue.control(None, 1, 0))
    finally:
        with contextlib.suppress(OSError):
            queue.close()


def _check_captured_child_exit(
    pid: int, *, allow_reap: bool = True
) -> tuple[bool, int | None]:
    use_waitid = sys.platform != "win32" and not (
        sys.platform == "darwin" and sys.version_info < (3, 13)
    )
    if use_waitid:
        waitid_fn = getattr(os, "waitid", None)
        p_pid = getattr(os, "P_PID", None)
        wexited = getattr(os, "WEXITED", None)
        wnowait = getattr(os, "WNOWAIT", None)
        if (
            callable(waitid_fn)
            and isinstance(p_pid, int)
            and isinstance(wexited, int)
            and isinstance(wnowait, int)
        ):
            try:
                info = waitid_fn(p_pid, pid, wexited | os.WNOHANG | wnowait)
            except ChildProcessError:
                return True, None
            return info is not None, None
    elif sys.platform == "darwin":
        peeked = _kqueue_peek_exited(pid)
        if peeked is not None:
            return peeked, None
        if not allow_reap:
            return False, None
    reaped = try_reap_process(pid)
    if reaped is not None:
        return True, reaped
    return False, None


def _drain_fd_chunk(fd: int, buf: bytearray, max_output_bytes: int | None) -> bool:
    try:
        chunk = os.read(fd, _CAPTURE_CHUNK_BYTES)
    except BlockingIOError:
        return True
    except OSError:
        return False
    if not chunk:
        return False
    if max_output_bytes is None:
        buf.extend(chunk)
    else:
        room = max_output_bytes - len(buf)
        if room > 0:
            buf.extend(chunk[:room])
    return True


def _drain_remaining_nonblocking(
    fds: dict[int, bytearray], max_output_bytes: int | None
) -> None:
    for fd, buf in list(fds.items()):
        while True:
            try:
                chunk = os.read(fd, _CAPTURE_CHUNK_BYTES)
            except (BlockingIOError, OSError):
                break
            if not chunk:
                break
            if max_output_bytes is None:
                buf.extend(chunk)
            else:
                room = max_output_bytes - len(buf)
                if room > 0:
                    buf.extend(chunk[:room])


def _open_captured_poller(fds: Sequence[int]) -> _Poller:
    if sys.platform == "win32":
        raise NotImplementedError("select.poll unavailable on win32")
    poller = cast(_Poller, select.poll())
    mask = select.POLLIN | select.POLLHUP | select.POLLERR
    for fd in fds:
        poller.register(fd, mask)
    return poller


def _wait_captured_exit(pid: int, deadline: float | None) -> tuple[bool, int | None]:
    while True:
        exited, code = _check_captured_child_exit(pid, allow_reap=True)
        if exited:
            return True, code
        if deadline is None:
            time.sleep(0.01)
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, None
        time.sleep(min(remaining, 0.01))


def _poll_captured_pipes(
    pid: int,
    open_pipes: dict[int, bytearray],
    deadline: float | None,
    max_output_bytes: int | None,
) -> tuple[bool, int | None, bool]:
    poller = _open_captured_poller(list(open_pipes))
    while open_pipes:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, None, False
            timeout_ms = min(remaining, 0.05) * 1000.0
        else:
            timeout_ms = 50.0
        try:
            ready = poller.poll(timeout_ms)
        except InterruptedError:
            continue
        for fd, _event in ready:
            buf = open_pipes.get(fd)
            if buf is None:
                continue
            if not _drain_fd_chunk(fd, buf, max_output_bytes):
                with contextlib.suppress(KeyError, OSError):
                    poller.unregister(fd)
                with contextlib.suppress(OSError):
                    os.close(fd)
                open_pipes.pop(fd, None)
        if not open_pipes:
            break
        exited, code = _check_captured_child_exit(pid, allow_reap=False)
        if exited:
            _drain_remaining_nonblocking(open_pipes, max_output_bytes)
            return True, code, True
    completed, code = _wait_captured_exit(pid, deadline)
    return completed, code, False


def _resolve_captured_executable(executable: str) -> str:
    if os.sep not in executable:
        resolved = shutil.which(executable)
        if resolved is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), executable)
        return resolved
    if not os.path.exists(executable):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), executable)
    return executable


def run_posix_captured(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    capture_stderr: bool = False,
    max_output_bytes: int | None = None,
) -> tuple[int, bytes, bytes] | None:
    if not argv:
        raise ValueError("argv must not be empty")
    if sys.platform == "win32" or not posix_spawn_usable():
        raise NotImplementedError("os.posix_spawn unavailable")

    executable = _resolve_captured_executable(argv[0])
    spawned = posix_spawn_with_pipes(
        executable,
        argv,
        dict(os.environ if env is None else env),
        open_stdin=False,
        capture_stderr=capture_stderr,
    )
    if spawned is None:
        return None

    pid = spawned.pid
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    open_pipes: dict[int, bytearray] = {spawned.stdout_read_fd: stdout_buf}
    if spawned.stderr_read_fd is not None:
        open_pipes[spawned.stderr_read_fd] = stderr_buf

    deadline = None if timeout is None else time.monotonic() + timeout
    completed = False
    reaped_code: int | None = None
    held_pipes = False

    try:
        completed, reaped_code, held_pipes = _poll_captured_pipes(
            pid, open_pipes, deadline, max_output_bytes
        )
    finally:
        for fd in list(open_pipes):
            with contextlib.suppress(OSError):
                os.close(fd)
        open_pipes.clear()
        if (not completed or held_pipes) and reaped_code is None:
            kill_process_group(pid)
        if not completed:
            _reap_pid_async(pid)
        elif reaped_code is None:
            reaped_code = reap_process_blocking(
                pid, hard_cap_s=_active_reap_hard_cap_s()
            )

    if not completed:
        return None
    if reaped_code is None:
        raise PosixReapStatusUnknownError(pid)
    return (reaped_code, bytes(stdout_buf), bytes(stderr_buf))


@dataclass(frozen=True, slots=True)
class PosixCommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes


@dataclass(slots=True)
class AsyncPosixProcess:
    pid: int
    stdin_fd: int | None
    stdout_fd: int | None
    stderr_fd: int | None
    returncode: int | None = None
    _exit_desc: PosixExitDescriptor | None = None
    _exit_event: asyncio.Event | None = None
    _exit_confirmed: bool = False
    _loop: asyncio.AbstractEventLoop | None = None
    _returncode_lock: threading.Lock = field(default_factory=threading.Lock)
    _pid_lock: threading.Lock = field(default_factory=threading.Lock)

    def _set_returncode_once(self, code: int) -> int:
        with self._returncode_lock:
            if self.returncode is None:
                self.returncode = code
            return self.returncode

    def attach_exit_watch(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        allow_linux_syscall_fallback: bool = False,
    ) -> None:
        self._loop = loop
        event = asyncio.Event()
        self._exit_event = event
        try:
            desc = open_posix_exit_descriptor(
                self.pid, allow_linux_syscall_fallback=allow_linux_syscall_fallback
            )
        except ProcessLookupError:
            self._exit_confirmed = True
            event.set()
            return
        except OSError:
            return
        if desc is None:
            return
        try:
            loop.add_reader(desc.fd, self._on_exit_ready)
        except Exception:
            with contextlib.suppress(OSError):
                desc.close()
            return
        self._exit_desc = desc
        try:
            with self._pid_lock:
                exited, code = _check_captured_child_exit(self.pid)
                if exited:
                    if code is None:
                        kill_process_group(self.pid)
                    else:
                        self._set_returncode_once(code)
        except OSError:
            self.detach_exit_watch()
            return
        if exited:
            self._exit_confirmed = True
            event.set()
            self.detach_exit_watch()

    def _on_exit_ready(self) -> None:
        desc = self._exit_desc
        if desc is None:
            return
        try:
            ready = desc.read_ready()
        except OSError:
            self.detach_exit_watch()
            if self._exit_event is not None:
                self._exit_event.set()
            return
        if ready:
            self._exit_confirmed = True
            if self._exit_event is not None:
                self._exit_event.set()
            self.detach_exit_watch()

    def detach_exit_watch(self) -> None:
        desc = self._exit_desc
        if desc is None:
            return
        self._exit_desc = None
        if self._loop is not None:
            with contextlib.suppress(OSError, RuntimeError):
                self._loop.remove_reader(desc.fd)
        with contextlib.suppress(OSError):
            desc.close()

    def kill_group_before_reap(self) -> None:
        if self.returncode is not None:
            return
        with self._pid_lock:
            if self.returncode is not None:
                return
            kill_process_group(self.pid)

    def try_kill_group_and_reap(self) -> int | None:
        if sys.platform == "win32":
            raise NotImplementedError
        if self.returncode is not None:
            return self.returncode
        with self._pid_lock:
            if self.returncode is not None:
                return self.returncode
            exited, code = _check_captured_child_exit(self.pid)
            if not exited:
                return None
            if code is None:
                kill_process_group(self.pid)
                code = try_reap_process(self.pid)
                if code is None:
                    return None
            result = self._set_returncode_once(code)
        self.detach_exit_watch()
        return result

    def try_reap(self) -> int | None:
        if sys.platform == "win32":
            raise NotImplementedError
        if self.returncode is not None:
            return self.returncode
        with self._pid_lock:
            if self.returncode is not None:
                return self.returncode
            code = try_reap_process(self.pid)
            if code is None:
                return None
            result = self._set_returncode_once(code)
        self.detach_exit_watch()
        return result

    def close_pipes(self) -> None:
        for attr in ("stdin_fd", "stdout_fd", "stderr_fd"):
            fd = getattr(self, attr)
            if fd is not None:
                setattr(self, attr, None)
                with contextlib.suppress(OSError):
                    os.close(fd)


def _reap_async_process_blocking(proc: AsyncPosixProcess) -> None:
    if sys.platform == "win32" or proc.returncode is not None:
        return
    hard_cap_s = _active_reap_hard_cap_s()
    deadline = time.monotonic() + hard_cap_s
    step = 0.01
    while True:
        with proc._pid_lock:
            if proc.returncode is not None:
                return
            try:
                waited_pid, status = os.waitpid(proc.pid, os.WNOHANG)
            except InterruptedError:
                continue
            except ChildProcessError:
                proc._set_returncode_once(-1)
                return
            if waited_pid == proc.pid:
                proc._set_returncode_once(os.waitstatus_to_exitcode(status))
                return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _mark_stuck_reap(proc.pid, hard_cap_s)
            return
        time.sleep(min(step, remaining))
        step = min(step * 2.0, 0.5)


def _spawn_posix_shell_sync(
    command: str, cwd: str, env: Mapping[str, str], cancel_event: threading.Event
) -> AsyncPosixProcess | None:
    if cancel_event.is_set():
        return None
    cwd_path = validate_posix_cwd(cwd)
    if cancel_event.is_set():
        return None
    shell_exe = posix_shell_executable()
    argv = posix_shell_wrapper_argv(shell_exe, cwd_path, command)
    pipes = posix_spawn_with_pipes(
        shell_exe,
        argv,
        env,
        cwd=None,
        open_stdin=True,
        capture_stderr=True,
        cancel_event=cancel_event,
    )
    if pipes is None:
        return None
    return AsyncPosixProcess(
        pid=pipes.pid,
        stdin_fd=pipes.stdin_write_fd,
        stdout_fd=pipes.stdout_read_fd,
        stderr_fd=pipes.stderr_read_fd,
    )


def _log_late_reap_exception[T](pid: int, future: concurrent.futures.Future[T]) -> None:
    if future.cancelled():
        return
    exc = future.exception()
    if exc is not None:
        logger.error("late reap of pid %d failed", pid, exc_info=exc)


def _reap_pid_async(pid: int) -> None:
    hard_cap_s = _active_reap_hard_cap_s()

    def _blocking_reap() -> int | None:
        return reap_process_blocking(pid, hard_cap_s=hard_cap_s)

    try:
        future = submit_to_executor("reap", _blocking_reap)
    except PosixSpawnBackpressureError:
        future = submit_reap_overflow(_blocking_reap)
    future.add_done_callback(lambda done: _log_late_reap_exception(pid, done))


def _cleanup_late_async_process(proc: AsyncPosixProcess | None) -> None:
    if proc is None:
        return
    proc.close_pipes()
    proc.kill_group_before_reap()
    if proc.try_reap() is None:
        pid = proc.pid
        try:
            future = submit_to_executor("reap", _reap_async_process_blocking, proc)
        except PosixSpawnBackpressureError:
            future = submit_reap_overflow(_reap_async_process_blocking, proc)
        future.add_done_callback(lambda done: _log_late_reap_exception(pid, done))


async def spawn_posix_shell_off_loop(
    loop: asyncio.AbstractEventLoop,
    command: str,
    cwd: str,
    env: Mapping[str, str],
    *,
    allow_linux_syscall_fallback: bool = True,
) -> AsyncPosixProcess:
    cancel_event = threading.Event()
    proc = await run_cancellable_in_executor(
        "spawn",
        _spawn_posix_shell_sync,
        command,
        cwd,
        env,
        cancel_event,
        cancel_event=cancel_event,
        on_late_result=_cleanup_late_async_process,
        loop=loop,
    )
    if proc is None:
        raise asyncio.CancelledError
    proc.attach_exit_watch(
        loop, allow_linux_syscall_fallback=allow_linux_syscall_fallback
    )
    return proc


async def _read_fd_capped(
    loop: asyncio.AbstractEventLoop, proc: AsyncPosixProcess, attr: str, limit: int
) -> bytes:
    if sys.platform == "win32":
        raise NotImplementedError
    fd = getattr(proc, attr)
    if fd is None:
        return b""
    os.set_blocking(fd, False)
    chunks: list[bytes] = []
    size = 0
    done: asyncio.Future[bytes] = loop.create_future()

    def finish() -> None:
        with contextlib.suppress(OSError, RuntimeError):
            loop.remove_reader(fd)
        if not done.done():
            done.set_result(b"".join(chunks))

    def on_readable() -> None:
        nonlocal size
        try:
            chunk = os.read(fd, _CAPTURE_CHUNK_BYTES)
        except BlockingIOError:
            return
        except OSError:
            finish()
            return
        if not chunk:
            finish()
            return
        remaining = limit - size
        if remaining > 0:
            chunks.append(chunk[:remaining])
            size += min(len(chunk), remaining)

    loop.add_reader(fd, on_readable)
    try:
        return await done
    finally:
        with contextlib.suppress(OSError, RuntimeError):
            loop.remove_reader(fd)
        if getattr(proc, attr) == fd:
            setattr(proc, attr, None)
            with contextlib.suppress(OSError):
                os.close(fd)


async def _write_fd(
    loop: asyncio.AbstractEventLoop, proc: AsyncPosixProcess, data: bytes
) -> None:
    if sys.platform == "win32":
        raise NotImplementedError
    fd = proc.stdin_fd
    if fd is None:
        return
    if not data:
        proc.stdin_fd = None
        with contextlib.suppress(OSError):
            os.close(fd)
        return
    os.set_blocking(fd, False)
    view = memoryview(data)
    offset = 0
    done: asyncio.Future[None] = loop.create_future()

    def finish() -> None:
        with contextlib.suppress(OSError, RuntimeError):
            loop.remove_writer(fd)
        if not done.done():
            done.set_result(None)

    def on_writable() -> None:
        nonlocal offset
        try:
            written = os.write(fd, view[offset : offset + _CAPTURE_CHUNK_BYTES])
        except BlockingIOError:
            return
        except (ConnectionResetError, BrokenPipeError, OSError):
            finish()
            return
        if written == 0:
            finish()
            return
        offset += written
        if offset >= len(view):
            finish()

    loop.add_writer(fd, on_writable)
    try:
        await done
    finally:
        with contextlib.suppress(OSError, RuntimeError):
            loop.remove_writer(fd)
        if proc.stdin_fd == fd:
            proc.stdin_fd = None
            with contextlib.suppress(OSError):
                os.close(fd)


async def _wait_async_posix_exit(
    loop: asyncio.AbstractEventLoop, proc: AsyncPosixProcess
) -> None:
    if proc.returncode is not None:
        return
    event = proc._exit_event
    if proc._exit_desc is not None and event is not None:
        await event.wait()
        if proc._exit_confirmed:
            proc.kill_group_before_reap()
            if proc.try_reap() is not None:
                return
    elif proc._exit_confirmed:
        proc.kill_group_before_reap()
        if proc.try_reap() is not None:
            return
    if proc.returncode is None:
        cancel_event = threading.Event()
        code = await run_cancellable_in_executor(
            "reap",
            wait_exit_fallback,
            cancel_event,
            proc.try_kill_group_and_reap,
            cancel_event=cancel_event,
            loop=loop,
        )
        if code is not None:
            proc.returncode = code


async def kill_async_posix_process(
    loop: asyncio.AbstractEventLoop,
    proc: AsyncPosixProcess,
    *,
    reap_timeout_s: float | None = None,
) -> None:
    proc.close_pipes()
    if proc.returncode is not None:
        proc.detach_exit_watch()
        return
    proc.kill_group_before_reap()
    if proc.try_reap() is not None:
        proc.detach_exit_watch()
        return
    try:
        cf_future = submit_to_executor("reap", _reap_async_process_blocking, proc)
    except PosixSpawnBackpressureError:
        cf_future = submit_reap_overflow(_reap_async_process_blocking, proc)
    reap_wait = asyncio.shield(asyncio.wrap_future(cf_future, loop=loop))
    try:
        if reap_timeout_s is None:
            await reap_wait
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(reap_wait, timeout=reap_timeout_s)
    finally:
        proc.detach_exit_watch()


async def _wait_exit_and_stop_stdin(
    loop: asyncio.AbstractEventLoop,
    proc: AsyncPosixProcess,
    stdin_task: asyncio.Task[None],
) -> None:
    try:
        await _wait_async_posix_exit(loop, proc)
    finally:
        if not stdin_task.done():
            stdin_task.cancel()


async def run_posix_shell_command(
    command: str,
    *,
    cwd: str,
    timeout_s: float,
    stdin: bytes,
    extra_env: Mapping[str, str],
    base_env: Callable[[], Mapping[str, str]],
    max_output_bytes: int,
    allow_linux_syscall_fallback: bool = True,
) -> PosixCommandResult:
    loop = asyncio.get_running_loop()
    proc: AsyncPosixProcess | None = None
    try:
        async with asyncio.timeout(timeout_s):
            env_cancel = threading.Event()
            base = await run_cancellable_in_executor(
                "spawn", base_env, cancel_event=env_cancel, loop=loop
            )
            env = {**base, **extra_env}
            proc = await spawn_posix_shell_off_loop(
                loop,
                command,
                cwd,
                env,
                allow_linux_syscall_fallback=allow_linux_syscall_fallback,
            )
            async with asyncio.TaskGroup() as tg:
                stdout_task = tg.create_task(
                    _read_fd_capped(loop, proc, "stdout_fd", max_output_bytes)
                )
                stderr_task = tg.create_task(
                    _read_fd_capped(loop, proc, "stderr_fd", max_output_bytes)
                )
                stdin_task = tg.create_task(_write_fd(loop, proc, stdin))
                tg.create_task(_wait_exit_and_stop_stdin(loop, proc, stdin_task))
    finally:
        if proc is not None:
            await kill_async_posix_process(loop, proc, reap_timeout_s=timeout_s)
    assert proc is not None
    return PosixCommandResult(
        returncode=-1 if proc.returncode is None else proc.returncode,
        stdout=stdout_task.result(),
        stderr=stderr_task.result(),
    )


__all__ = [
    "POSIX_RESTORE_SIGNAL_NAMES",
    "AsyncPosixProcess",
    "ExecutorConcern",
    "ExecutorQueueSnapshot",
    "PosixCommandResult",
    "PosixExitDescriptor",
    "PosixReapStatusUnknownError",
    "PosixSpawnBackpressureError",
    "PosixSpawnExecutors",
    "SpawnedPipes",
    "build_posix_file_actions",
    "configure_executors",
    "executor_peak_queue_depths",
    "executor_queue_depths",
    "executor_rejected_counts",
    "executor_snapshots",
    "int_attrs",
    "kill_async_posix_process",
    "kill_process_group",
    "mark_posix_spawn_refused",
    "move_fd_above_stdio",
    "open_fds_above_stdio",
    "open_posix_exit_descriptor",
    "open_stdio_pipe",
    "posix_cwd_exec_argv",
    "posix_restore_signals",
    "posix_shell_executable",
    "posix_shell_wrapper_argv",
    "posix_spawn_refused",
    "posix_spawn_usable",
    "posix_spawn_with_pipes",
    "reap_process_blocking",
    "reset_executors",
    "reset_posix_spawn_refused",
    "reset_stuck_reap_count",
    "run_cancellable_in_executor",
    "run_in_executor",
    "run_posix_captured",
    "run_posix_shell_command",
    "spawn_posix_shell_off_loop",
    "stuck_reap_count",
    "submit_reap_overflow",
    "submit_to_executor",
    "try_reap_process",
    "validate_posix_cwd",
    "wait_exit_fallback",
]
