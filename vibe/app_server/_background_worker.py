"""The app server's background worker: one child process, started on first use.

Background work (worktree reaps and retention first; git status and other
walks over every session next) runs Python for seconds at a time.
On a thread of the app server it would hold the GIL that every session of a
multiplexed process shares, and freeze them all while it runs; a process of
its own does not.

Callers name a job and get a future. Nothing here blocks the event loop: a
writer thread starts the process (and restarts it once it died) and sends the
requests, a reader thread resolves the futures. The worker side is
``_background_worker_process.py``; a job set is a ``module:function`` it
imports, so adding jobs is adding a function returning ``{name: Job}`` and
registering it with ``add_jobs`` before the first submit.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass, field
import itertools
import json
import os
import queue
import subprocess
import sys
import threading
import time
from typing import IO, Any

from vibe.app_server._background_worker_process import FLAG
from vibe.core.paths import VIBE_HOME
from vibe.observability.logging import logger
from vibe.utils.session_environment import environ_snapshot

_CLOSE_TIMEOUT_S = 2.0
_IDLE_TIMEOUT_S = 60.0
# Past this many deaths in the window, wait for the next job to start it again.
_MAX_RECOVERIES = 3
_RECOVERY_WINDOW_S = 60.0
_STDERR_TAIL_LINES = 20
_STDERR_TAIL_BYTES = 4096


class BackgroundWorkerError(Exception): ...


class BackgroundWorkerClosedError(BackgroundWorkerError): ...


class BackgroundWorkerDiedError(BackgroundWorkerError):
    def __init__(self, returncode: int, stderr: str = "") -> None:
        super().__init__(returncode)
        self.returncode = returncode
        self.stderr = stderr

    def __str__(self) -> str:
        if not self.stderr:
            return str(self.returncode)
        return f"{self.returncode}; stderr:\n{self.stderr}"


class BackgroundWorkerOutdatedError(BackgroundWorkerError):
    """The interpreter this process started with is gone: Vibe was updated."""

    def __init__(self) -> None:
        super().__init__(
            "Vibe was updated while this agent was running: restart it to run "
            "background jobs again"
        )


class BackgroundJobError(BackgroundWorkerError):
    def __init__(self, job: str, error_type: str, message: str) -> None:
        super().__init__(f"Background job {job} failed: {error_type}: {message}")
        self.error_type = error_type


@dataclass(slots=True)
class _Pending:
    job: str
    future: Future[Any]
    # The process it was sent to: that process's death fails it.
    generation: int | None = None


@dataclass(frozen=True, slots=True)
class _Request:
    id: int
    line: bytes


class _StderrTail:
    """The worker's last stderr lines, drained as written so a full pipe never blocks it."""

    def __init__(self, stream: IO[bytes]) -> None:
        self._lock = threading.Lock()
        self._lines: deque[bytes] = deque(maxlen=_STDERR_TAIL_LINES)
        self._thread = threading.Thread(
            target=self._drain,
            args=(stream,),
            name="vibe-background-stderr",
            daemon=True,
        )
        self._thread.start()

    def wait_text(self) -> str:
        # A process the worker started can hold the pipe open past the worker's end.
        self._thread.join(_CLOSE_TIMEOUT_S)
        with self._lock:
            tail = b"".join(self._lines)[-_STDERR_TAIL_BYTES:]
        return tail.decode(errors="replace").strip()

    def _drain(self, stream: IO[bytes]) -> None:
        try:
            with stream:
                while line := stream.readline(_STDERR_TAIL_BYTES):
                    with self._lock:
                        self._lines.append(line)
                    _forward_to_stderr(line)
        except (OSError, ValueError):
            pass


@dataclass(slots=True)
class _Running:
    process: subprocess.Popen[bytes]
    generation: int
    stdin: IO[bytes] = field(init=False)
    stderr: _StderrTail = field(init=False)
    stopping_idle: bool = False

    def __post_init__(self) -> None:
        assert self.process.stdin is not None
        assert self.process.stderr is not None
        self.stdin = self.process.stdin
        self.stderr = _StderrTail(self.process.stderr)


class BackgroundWorker:
    def __init__(
        self,
        *,
        command: Sequence[str] | None = None,
        idle_timeout: float | None = _IDLE_TIMEOUT_S,
    ) -> None:
        self._command = None if command is None else tuple(command)
        self._idle_timeout = idle_timeout
        self._job_sets: list[str] = []
        self._recoveries: list[Callable[[], None]] = []
        self._idle_checks: list[Callable[[BackgroundWorker], bool]] = []
        self._lock = threading.Lock()
        self._outbox: queue.SimpleQueue[_Request | None] = queue.SimpleQueue()
        self._pending: dict[int, _Pending] = {}
        self._ids = itertools.count(1)
        self._writer: threading.Thread | None = None
        self._running: _Running | None = None
        self._idle_timer: threading.Timer | None = None
        self._idle_check_thread: int | None = None
        self._activity_seq = 0
        self._generation = 0
        self._deaths: deque[float] = deque(maxlen=_MAX_RECOVERIES)
        self._closed = False

    def add_jobs(
        self,
        job_set: str,
        *,
        after_restart: Callable[[], None] | None = None,
        is_idle: Callable[[BackgroundWorker], bool] | None = None,
    ) -> None:
        """Serve the jobs ``job_set`` (``module:function``) returns.

        ``after_restart`` runs once the worker died with work in it, to queue
        that work again; whatever a job kept in memory went with the process.
        ``is_idle`` reports whether a job set has no deferred work left in the
        worker process before an idle shutdown stops it.
        """
        with self._lock:
            if self._writer is not None:
                raise RuntimeError("Jobs must be added before the worker starts")
            self._job_sets.append(job_set)
            if after_restart is not None:
                self._recoveries.append(after_restart)
            if is_idle is not None:
                self._idle_checks.append(is_idle)

    @property
    def pid(self) -> int | None:
        with self._lock:
            return None if self._running is None else self._running.process.pid

    def submit(self, job: str, args: Any = None) -> Future[Any]:
        """Never blocks: callable from the event loop and from any thread."""
        future: Future[Any] = Future()
        request_id = next(self._ids)
        try:
            line = _encode({"id": request_id, "job": job, "args": args})
        except (TypeError, ValueError) as exc:
            future.set_exception(BackgroundJobError(job, type(exc).__name__, str(exc)))
            return future
        with self._lock:
            if self._closed:
                future.set_exception(BackgroundWorkerClosedError())
                return future
            if self._idle_check_thread != threading.get_ident():
                self._activity_seq += 1
            self._cancel_idle_timer_locked()
            self._pending[request_id] = _Pending(job, future)
            if self._writer is None:
                self._writer = threading.Thread(
                    target=self._write_loop, name="vibe-background-writer", daemon=True
                )
                self._writer.start()
        self._outbox.put(_Request(request_id, line))
        return future

    async def run(self, job: str, args: Any = None) -> Any:
        return await asyncio.wrap_future(self.submit(job, args))

    def post(self, job: str, args: Any = None) -> None:
        self.submit(job, args).add_done_callback(_log_unattended_failure)

    async def close(self) -> None:
        await asyncio.to_thread(self.close_now)

    def close_now(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._cancel_idle_timer_locked()
            running = self._running
            self._running = None
            pending = list(self._pending.values())
            self._pending.clear()
        self._outbox.put(None)
        for entry in pending:
            _fail(entry.future, BackgroundWorkerClosedError())
        if running is None:
            return
        process = running.process
        try:
            running.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            process.wait(timeout=_CLOSE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _write_loop(self) -> None:
        while (request := self._outbox.get()) is not None:
            line = request.line
            while True:
                try:
                    running = self._current()
                except (OSError, BackgroundWorkerOutdatedError) as exc:
                    with self._lock:
                        entry = self._pending.pop(request.id, None)
                    if entry is not None:
                        _fail(entry.future, exc)
                    logger.warning("Could not start the background worker: %s", exc)
                    break
                if running is None:
                    break
                with self._lock:
                    entry = self._pending.get(request.id)
                    if entry is None:
                        break
                    # A process that died since: send to the next one.
                    if self._running is not running:
                        continue
                    entry.generation = running.generation
                try:
                    running.stdin.write(line)
                    running.stdin.flush()
                except (OSError, ValueError):
                    # The reader sees the process end and fails the request.
                    pass
                break

    def _current(self) -> _Running | None:
        with self._lock:
            if self._closed:
                return None
            if self._running is not None:
                return self._running
            job_sets = tuple(self._job_sets)
        process = self._spawn(job_sets)
        with self._lock:
            running = None
            if not self._closed:
                self._generation += 1
                running = _Running(process, self._generation)
                self._running = running
        if running is None:
            process.kill()
            process.wait()
            return None
        threading.Thread(
            target=self._read_loop,
            args=(running,),
            name="vibe-background-reader",
            daemon=True,
        ).start()
        return running

    def _spawn(self, job_sets: Sequence[str]) -> subprocess.Popen[bytes]:
        command = [*(self._command or _default_command()), *job_sets]
        home = VIBE_HOME.path
        home.mkdir(parents=True, exist_ok=True)
        try:
            return subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                # The worker reads VIBE_HOME as this process does, and stands
                # outside every worktree: on Windows a working directory cannot
                # be deleted.
                env={**environ_snapshot(), "VIBE_HOME": str(home)},
                cwd=home,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except FileNotFoundError as exc:
            raise BackgroundWorkerOutdatedError() from exc

    def _read_loop(self, running: _Running) -> None:
        stdout = running.process.stdout
        assert stdout is not None
        for line in stdout:
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            if not isinstance(message, dict):
                logger.warning(
                    "Ignoring a malformed background worker answer: %r", line
                )
                continue
            request_id: Any = message.get("id")
            with self._lock:
                entry = self._pending.pop(request_id, None)
                if not self._pending and self._running is running:
                    self._arm_idle_timer_locked(running)
            if entry is None:
                continue
            if (error := message.get("error")) is not None:
                _fail(
                    entry.future,
                    BackgroundJobError(entry.job, error["type"], error["message"]),
                )
            else:
                _resolve(entry.future, message.get("result"))
        returncode = running.process.wait()
        with self._lock:
            if self._running is running:
                self._running = None
                self._cancel_idle_timer_locked()
            lost = [
                self._pending.pop(request_id)
                for request_id, entry in tuple(self._pending.items())
                if entry.generation == running.generation
            ]
            closing = self._closed
            idle_stop = running.stopping_idle
            recover = not closing and not idle_stop and self._may_recover()
            recoveries = tuple(self._recoveries)
        stopped = closing or idle_stop
        stderr = "" if stopped and not lost else running.stderr.wait_text()
        for entry in lost:
            _fail(entry.future, BackgroundWorkerDiedError(returncode, stderr))
        if stopped:
            return
        logger.warning(
            "Background worker %s exited with %s",
            running.process.pid,
            BackgroundWorkerDiedError(returncode, stderr),
        )
        if not recover:
            return
        for recovery in recoveries:
            try:
                recovery()
            # Broad: one job set's recovery must not stop the others'.
            except Exception as exc:
                logger.warning("Background worker recovery failed", exc_info=exc)

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _arm_idle_timer_locked(self, running: _Running) -> None:
        if (
            self._idle_timeout is None
            or self._closed
            or running.stopping_idle
            or self._idle_check_thread is not None
        ):
            return
        self._cancel_idle_timer_locked()
        timer = threading.Timer(self._idle_timeout, self._stop_if_idle, args=(running,))
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _stop_if_idle(self, running: _Running) -> None:
        with self._lock:
            if (
                self._closed
                or self._running is not running
                or self._pending
                or self._idle_check_thread is not None
            ):
                return
            self._idle_timer = None
            self._idle_check_thread = threading.get_ident()
            checks = tuple(self._idle_checks)
            seq_before = self._activity_seq
        rearm = False
        try:
            for check in checks:
                if not check(self):
                    rearm = True
                    return
        except Exception:
            rearm = True
            return
        finally:
            with self._lock:
                self._idle_check_thread = None
                if rearm and self._running is running and not self._pending:
                    self._arm_idle_timer_locked(running)
        with self._lock:
            if (
                self._closed
                or self._running is not running
                or self._pending
                or self._activity_seq != seq_before
            ):
                if not self._closed and self._running is running and not self._pending:
                    self._arm_idle_timer_locked(running)
                return
            running.stopping_idle = True
            self._running = None
            self._idle_timer = None
        try:
            running.stdin.close()
        except (OSError, ValueError):
            pass

    def _may_recover(self) -> bool:
        now = time.monotonic()
        self._deaths.append(now)
        return not (
            len(self._deaths) == _MAX_RECOVERIES
            and now - self._deaths[0] < _RECOVERY_WINDOW_S
        )


def _default_command() -> list[str]:
    # A frozen build has no interpreter to run a module with: it runs itself,
    # and its entry point serves the worker on FLAG.
    if getattr(sys, "frozen", False):
        return [sys.executable, FLAG]
    # A wrapped interpreter (Nix) gets Vibe's packages on sys.path from its
    # launcher script, which the bare interpreter run here does not run.
    return [
        sys.executable,
        "-P",
        "-c",
        f"import sys; path = {_import_path()!r}; "
        "sys.path[:] = [*path, *(entry for entry in sys.path if entry not in path)]; "
        "from vibe.app_server._background_worker_process import main; main()",
    ]


def _import_path() -> list[str]:
    # Without -P the first entry is the script's or the working directory: never the worker's.
    entries = sys.path if sys.flags.safe_path else sys.path[1:]
    return [entry for entry in entries if os.path.isabs(entry)]


def _forward_to_stderr(line: bytes) -> None:
    try:
        sys.stderr.write(line.decode(errors="replace"))
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        pass


def _resolve(future: Future[Any], result: Any) -> None:
    try:
        future.set_result(result)
    except InvalidStateError:
        pass


def _encode(message: dict[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


def _fail(future: Future[Any], error: BaseException) -> None:
    try:
        future.set_exception(error)
    except InvalidStateError:
        pass


def _log_unattended_failure(future: Future[Any]) -> None:
    if future.cancelled():
        return
    error = future.exception()
    if error is None or isinstance(error, BackgroundWorkerClosedError):
        return
    logger.warning("Background job failed", exc_info=error)


__all__ = [
    "BackgroundJobError",
    "BackgroundWorker",
    "BackgroundWorkerClosedError",
    "BackgroundWorkerDiedError",
    "BackgroundWorkerError",
    "BackgroundWorkerOutdatedError",
]
