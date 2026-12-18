"""Private asyncio subprocess wrapper backed by a Windows Job Object.

Composes the Win32 primitives in ``_windows_job.py`` to spawn an asyncio
subprocess suspended inside a ``KILL_ON_JOB_CLOSE`` Job Object before resuming
its primary thread, terminate the full Job tree with bounded wait, and clear
``KILL_ON_JOB_CLOSE`` on ordinary exit without breaking away from an outer Job.

ADR 0001 ownership note: kept private under ``vibe.app_server._process`` alongside
``_windows_job.py`` rather than extending ``async_subprocess.py`` (whose
Windows ``kill_async_subprocess`` uses post-hoc ``taskkill /F /T /PID``, which
can miss descendants after the leader exits and cannot own a suspended child or
preserve detached helpers via ``clear_kill_on_close``). Consolidation with
``async_subprocess.py`` and Harness Job helpers stays deferred until native
Windows CI confirms this contract and app-server wiring lands.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import suppress
import logging
from pathlib import Path
import time
from typing import IO

from vibe.app_server._process._windows_job import (
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    CREATE_SUSPENDED,
    WindowsJob,
    create_windows_job,
    resume_primary_thread,
    retry_job_op,
)

logger = logging.getLogger(__name__)

_DEFAULT_CLEANUP_TIMEOUT_SECONDS = 1.0
_POLL_INTERVAL_SECONDS = 0.02
_monotonic = time.monotonic
_sleep = asyncio.sleep


class WindowsJobProcess:
    """An asyncio subprocess owned by a Windows ``KILL_ON_JOB_CLOSE`` Job Object."""

    def __init__(self, process: asyncio.subprocess.Process, job: WindowsJob) -> None:
        self._process = process
        self._job = job

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    async def wait(self) -> int:
        return await self._process.wait()

    async def terminate(
        self, *, timeout_seconds: float = _DEFAULT_CLEANUP_TIMEOUT_SECONDS
    ) -> bool:
        """Terminate the entire Job tree and wait boundedly until it empties."""
        try:
            self._job.terminate()
        except OSError:
            logger.warning(
                "Failed to terminate Windows Job Object; falling back to leader kill",
                exc_info=True,
            )
            with suppress(ProcessLookupError, OSError):
                self._process.kill()
        return await self._wait_until_empty(timeout_seconds)

    def close(self) -> bool:
        """Close the Job handle with KILL_ON_JOB_CLOSE still active (abort path)."""
        return retry_job_op(self._job.close, action="close Windows Job Object handle")

    def release_on_exit(self) -> bool:
        """Clear KILL_ON_JOB_CLOSE and close the Job handle after ordinary exit."""
        cleared = retry_job_op(
            self._job.clear_kill_on_close,
            action="clear KILL_ON_JOB_CLOSE on Windows Job Object",
        )
        closed = self.close()
        return cleared and closed

    def _job_empty(self) -> bool:
        try:
            return self._job.active_processes() == 0
        except OSError:
            return False

    async def _wait_until_empty(self, timeout_seconds: float) -> bool:
        # Proactor's wait_for_handle callback populates process.returncode on exit
        # without an extra wait() task, so polling both avoids task-cleanup races.
        deadline = _monotonic() + max(timeout_seconds, 0.0)
        while True:
            if self._process.returncode is not None and self._job_empty():
                return True
            remaining = deadline - _monotonic()
            if remaining <= 0:
                return False
            await _sleep(min(_POLL_INTERVAL_SECONDS, remaining))


async def spawn_in_windows_job(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    stdin: int | IO[bytes] = asyncio.subprocess.DEVNULL,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
    cleanup_timeout_seconds: float = _DEFAULT_CLEANUP_TIMEOUT_SECONDS,
) -> WindowsJobProcess:
    """Spawn a suspended Windows child, assign it to a Job Object, then resume it."""
    job = create_windows_job()
    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=None if env is None else dict(env),
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            creationflags=(
                CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED | CREATE_NO_WINDOW
            ),
        )
        job.assign(process.pid)
        resume_primary_thread(process.pid)
    except BaseException:
        try:
            if process is not None:
                with suppress(ProcessLookupError, OSError):
                    process.kill()
                with suppress(OSError, TimeoutError):
                    await asyncio.wait_for(
                        process.wait(), timeout=cleanup_timeout_seconds
                    )
        finally:
            retry_job_op(
                job.close, action="close Windows Job Object handle after spawn failure"
            )
        raise
    return WindowsJobProcess(process, job)


__all__ = ["WindowsJobProcess", "spawn_in_windows_job"]
