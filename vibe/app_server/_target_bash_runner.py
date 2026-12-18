"""Private async foreground ``bash`` runner for target runtime Sessions.

Runs host shell commands directly on the event loop without occupying a worker
thread while waiting, keeping ``sandbox_helpers`` shell resolution, workspace
validation, timeout, output bounds, and result formatting while reusing the
private POSIX process-group, POSIX two-pipe in-memory capture, and Windows Job
Object lifecycle helpers. On POSIX, a call whose clients follow its result sees
the command's output while it runs (see ``_LiveOutput``).
"""

from __future__ import annotations

import asyncio
import codecs
from collections.abc import Callable, Mapping
from contextlib import suppress
import os
from pathlib import Path
import shlex
import tempfile
import time
from typing import IO, Protocol

from mistralai.vibe.harness.runtime.capabilities import (
    ActionResultReporter,
    ProvidedToolInvocationSucceeded,
)
from mistralai.vibe.harness.runtime.sandbox.partial_results import (
    call_partial_results_target,
)
from mistralai.vibe.harness.sandbox_helpers import (
    DEFAULT_BASH_TIMEOUT_SECONDS,
    MAX_BASH_CAPTURED_OUTPUT_BYTES,
    MAX_BASH_OUTPUT_BYTES,
)
from mistralai.vibe.harness.sandbox_helpers.partial_result_frames import (
    FRAME_INTERVAL_SECONDS,
)
from mistralai.vibe.harness.sandbox_helpers.results import (
    SandboxToolError,
    SandboxToolResponse,
    build_bash_tool_response,
    build_sandbox_tool_failure,
    build_sandbox_tool_response,
)
from mistralai.vibe.harness.sandbox_helpers.shell import (
    WindowsCommandShell,
    resolve_command_shell,
    windows_command_args,
)
from mistralai.vibe.harness.sandbox_helpers.workspace import get_trusted_workspace
from pydantic import JsonValue

from vibe.app_server._effect_output_cap import EFFECT_OUTPUT_TEXT_MAX_CHARS
from vibe.app_server._posix_output_capture import PosixOutputCapture
from vibe.app_server._posix_output_discard import DiscardHandoffError
from vibe.app_server._process._posix_process_group import (
    PosixProcessGroup,
    spawn_posix_process_group,
)
from vibe.app_server._process._windows_job_process import spawn_in_windows_job
from vibe.utils.platform import is_windows

_TERM_GRACE_SECONDS = 0.5
_KILL_GRACE_SECONDS = 1.0
_CAPTURED_OUTPUT_LIMIT_BYTES = MAX_BASH_CAPTURED_OUTPUT_BYTES
_LEFTOVER_WRITER_GRACE_SECONDS = 0.2
_WINDOWS_OUTPUT_CHECK_INTERVAL_SECONDS = 0.01
_LIVE_OUTPUT_MAX_BYTES = EFFECT_OUTPUT_TEXT_MAX_CHARS
"""The most bytes of one stream, and characters of its command, a running
command publishes. It bounds memory and each publication; the projection caps the text clients see, both streams
together, at ``EFFECT_OUTPUT_TEXT_MAX_CHARS``. A sandboxed command shows less
(the helper's ``MAX_PROCESS_OUTPUT_BYTES``): its frames cross a sandbox's stderr,
where this output stays in the app server."""

_WINDOWS_SHELLS: dict[str, WindowsCommandShell | None] = {
    "unix": None,
    "git_bash": "git_bash",
    "powershell": "powershell",
}


class _ManagedProcess(Protocol):
    @property
    def returncode(self) -> int | None: ...
    async def wait(self) -> int | None: ...
    async def terminate(self, *, timeout_seconds: float) -> bool: ...
    def close(self) -> bool: ...
    def release_on_exit(self) -> bool: ...


async def run_target_bash(
    request: Mapping[str, object], *, env: Mapping[str, str] | None = None
) -> SandboxToolResponse:
    """Run a target Session foreground ``bash`` request asynchronously."""
    try:
        env_dict = None if env is None else dict(env)
        workspace, command, timeout, command_spec = _parse_bash_request(
            request, env=env_dict
        )
        if is_windows():
            return await _run_windows(
                command=command,
                command_spec=command_spec,
                workspace=workspace,
                timeout=timeout,
                env=env_dict,
            )
        live_output = _LiveOutput.open(command)
        completed = False
        try:
            response = await _run_posix(
                command=command,
                command_spec=command_spec,
                workspace=workspace,
                timeout=timeout,
                env=env_dict,
                on_output=None if live_output is None else live_output.feed,
            )
            completed = True
            return response
        finally:
            if live_output is not None:
                await live_output.aclose(send_unsent=completed)
    except SandboxToolError as error:
        return build_sandbox_tool_response(
            failure=build_sandbox_tool_failure(
                error.code, error.message, details=error.details
            )
        )


class _LiveOutput:
    """A running command's output so far, shown as its call's partial results.

    The target Harness gives a built-in call whose result clients follow an
    ``ActionResultReporter`` as its partial results target. ``feed`` takes the
    output as the capture reads it, and a task publishes the whole output so
    far, as the sandbox helper's frames do (``command``, ``stdout`` and
    ``stderr``), and as often (``FRAME_INTERVAL_SECONDS``), starting one
    interval in, so a command that ends sooner shows only its result. The
    command and each stream show at most ``_LIVE_OUTPUT_MAX_BYTES``; the result
    keeps its own limits and replaces what was shown. Once a command that showed
    output ended, what it printed last is shown too, so a client that only
    appends to the shown output, as ACP editors do, holds all of it. The model
    reads only the result, and a publication that fails is logged by the
    reporter, never failing the call.
    """

    def __init__(self, reporter: ActionResultReporter, command: str) -> None:
        self._reporter = reporter
        self._command = command[:_LIVE_OUTPUT_MAX_BYTES]
        self._shown = {"stdout": "", "stderr": ""}
        self._room = dict.fromkeys(self._shown, _LIVE_OUTPUT_MAX_BYTES)
        self._decoders = {
            stream: codecs.getincrementaldecoder("utf-8")(errors="replace")
            for stream in self._shown
        }
        self._fed = asyncio.Event()
        self._unsent = False
        self._published = False
        # Held while a publication runs, so the last one never cuts it short.
        self._publishing = asyncio.Lock()
        self._task = asyncio.create_task(self._publish())

    @classmethod
    def open(cls, command: str) -> _LiveOutput | None:
        """The live output of the call that runs now, if its host shows one."""
        reporter = call_partial_results_target()
        if not isinstance(reporter, ActionResultReporter):
            return None
        return cls(reporter, command)

    def feed(self, stream: str, data: bytes) -> None:
        room = self._room[stream]
        if room <= 0:
            return
        kept = data[:room]
        self._room[stream] = room - len(kept)
        if text := self._decoders[stream].decode(kept):
            self._shown[stream] += text
            self._unsent = True
            self._fed.set()

    async def aclose(self, *, send_unsent: bool) -> None:
        """Stop publishing; with ``send_unsent``, show what is not yet shown,
        after the publication that runs, if any, when some output was shown.
        """
        try:
            if send_unsent:
                async with self._publishing:
                    self._task.cancel()
        finally:
            # An interrupted command stops showing at once. The task ends
            # before the call does, even when the close itself is cancelled.
            await _cancel_and_join_uninterruptibly((self._task,))
        if not send_unsent or not self._published:
            return
        for stream, decoder in self._decoders.items():
            # Past the limit, a cut character is the limit's, not the command's.
            if self._room[stream] > 0 and (text := decoder.decode(b"", final=True)):
                self._shown[stream] += text
                self._unsent = True
        if self._unsent:
            await self._show()

    async def _publish(self) -> None:
        while True:
            await asyncio.sleep(FRAME_INTERVAL_SECONDS)
            await self._fed.wait()
            self._fed.clear()
            async with self._publishing:
                await self._show()

    async def _show(self) -> None:
        shown: JsonValue = {"command": self._command, **self._shown}
        self._unsent = False
        self._published = True
        await self._reporter.update(
            ProvidedToolInvocationSucceeded(structured_content=shown)
        )


def _parse_bash_request(
    request: Mapping[str, object], *, env: dict[str, str] | None = None
) -> tuple[Path, str, int, str | list[str]]:
    workspace = get_trusted_workspace(request)
    command = request.get("command")
    if not isinstance(command, str):
        raise ValueError("command must be a string")
    timeout = request.get("timeout_seconds", DEFAULT_BASH_TIMEOUT_SECONDS)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1:
        raise ValueError("timeout_seconds must be a positive integer")
    command_spec = _in_command_shell(
        command, request.get("command_environment", "unix"), env=env
    )
    return workspace, command, timeout, command_spec


async def _run_windows(
    *,
    command: str,
    command_spec: str | list[str],
    workspace: Path,
    timeout: int,
    env: dict[str, str] | None = None,
) -> SandboxToolResponse:
    with (
        tempfile.TemporaryFile() as stdout_file,
        tempfile.TemporaryFile() as stderr_file,
    ):
        managed = await _spawn_managed(
            command_spec, cwd=workspace, env=env, stdout=stdout_file, stderr=stderr_file
        )
        ordinary_exit = released = timed_out = output_limit_reached = False
        try:
            try:
                output_limit_reached = await _await_windows_exit_or_limit(
                    managed, (stdout_file, stderr_file), timeout=timeout
                )
                ordinary_exit = not output_limit_reached
            except TimeoutError:
                timed_out = True
                if await _stop_uninterruptibly(managed, force=True):
                    raise asyncio.CancelledError from None
            except BaseException:
                await _stop_uninterruptibly(managed)
                raise
            if output_limit_reached:
                if await _stop_uninterruptibly(managed, force=True):
                    raise asyncio.CancelledError from None
            if ordinary_exit:
                managed.release_on_exit()
                released = True
            stdout, stdout_truncated = _read_start_and_end(stdout_file)
            stderr, stderr_truncated = _read_start_and_end(stderr_file)
            returncode = managed.returncode if managed.returncode is not None else -1
        finally:
            if ordinary_exit:
                if not released:
                    managed.release_on_exit()
            else:
                managed.close()

    stderr = _append_output_notes(
        stderr,
        output_limit_reached=output_limit_reached,
        writers_left=False,
        handoff_warning=None,
    )
    return build_bash_tool_response(
        command=command,
        stdout=stdout,
        stderr=stderr,
        returncode=returncode,
        was_truncated=stdout_truncated or stderr_truncated,
        timed_out=timed_out,
        timeout_seconds=timeout,
    )


def _windows_outputs_exceeded(outputs: tuple[IO[bytes], ...]) -> bool:
    return any(
        os.fstat(output.fileno()).st_size > _CAPTURED_OUTPUT_LIMIT_BYTES
        for output in outputs
    )


async def _await_windows_exit_or_limit(
    managed: _ManagedProcess, outputs: tuple[IO[bytes], ...], *, timeout: int
) -> bool:
    wait_task = asyncio.create_task(managed.wait())
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            done, _ = await asyncio.wait(
                {wait_task},
                timeout=min(_WINDOWS_OUTPUT_CHECK_INTERVAL_SECONDS, remaining),
            )
            if done:
                wait_task.result()
                return False
            if managed.returncode is not None:
                return False
            if _windows_outputs_exceeded(outputs):
                return True
    finally:
        await _cancel_and_join_uninterruptibly((wait_task,))


async def _run_posix(
    *,
    command: str,
    command_spec: str | list[str],
    workspace: Path,
    timeout: int,
    env: dict[str, str] | None = None,
    on_output: Callable[[str, bytes], None] | None = None,
) -> SandboxToolResponse:
    capture = PosixOutputCapture.open(
        asyncio.get_running_loop(),
        limit_bytes=_CAPTURED_OUTPUT_LIMIT_BYTES,
        max_output_bytes=MAX_BASH_OUTPUT_BYTES,
        on_output=on_output,
    )
    managed: _ManagedProcess | None = None
    ordinary_exit = released = timed_out = output_limit_reached = False
    try:
        capture.start_reading()
        managed = await _spawn_posix_managed(
            command_spec, workspace=workspace, capture=capture, env=env
        )
        exit_observed = False

        def _mark_exit_observed() -> None:
            nonlocal exit_observed
            exit_observed = True

        try:
            output_limit_reached = await asyncio.wait_for(
                _await_exit_or_limit(
                    managed, capture, on_exit_observed=_mark_exit_observed
                ),
                timeout=timeout,
            )
            ordinary_exit = not output_limit_reached
        except TimeoutError:
            if exit_observed:
                ordinary_exit = True
            else:
                timed_out = True
                await _stop_or_release_on_timeout(managed, capture)
        except BaseException:
            ordinary_exit = released = await _cleanup_on_cancel(managed, capture)
            raise
        if output_limit_reached:
            ordinary_exit = await _finish_or_stop_on_limit(managed, capture)
            output_limit_reached = not ordinary_exit
            released = ordinary_exit
        if ordinary_exit and not released:
            managed.release_on_exit()
            released = True
        writers_left, handoff_warning = await _finish_posix_capture(capture)
        (stdout, stdout_truncated), (stderr, stderr_truncated) = capture.read_outputs()
        returncode = managed.returncode if managed.returncode is not None else -1
    finally:
        if managed is not None:
            if ordinary_exit:
                if not released:
                    managed.release_on_exit()
            else:
                managed.close()
        capture.abort_close()

    stderr = _append_output_notes(
        stderr,
        output_limit_reached=output_limit_reached,
        writers_left=writers_left,
        handoff_warning=handoff_warning,
    )
    return build_bash_tool_response(
        command=command,
        stdout=stdout,
        stderr=stderr,
        returncode=returncode,
        was_truncated=stdout_truncated or stderr_truncated,
        timed_out=timed_out,
        timeout_seconds=timeout,
    )


async def _stop_or_release_on_timeout(
    managed: _ManagedProcess, capture: PosixOutputCapture
) -> None:
    """Release an already-exited leader without signaling, or force-stop a live group."""
    if _leader_exited_unreaped(managed):
        managed.release_on_exit()
        return
    if await _stop_uninterruptibly(managed, force=True):
        await _handoff_on_cancel(capture)
        raise asyncio.CancelledError from None


async def _cleanup_on_cancel(
    managed: _ManagedProcess, capture: PosixOutputCapture
) -> bool:
    if _leader_exited_unreaped(managed):
        managed.release_on_exit()
        ordinary_exit = True
    else:
        capture.enter_termination_drain()
        await _stop_uninterruptibly(managed)
        ordinary_exit = False
    await _handoff_on_cancel(capture)
    return ordinary_exit


async def _handoff_on_cancel(capture: PosixOutputCapture) -> None:
    with suppress(DiscardHandoffError):
        await capture.finish_and_handoff(grace_seconds=0.0)


async def _finish_or_stop_on_limit(
    managed: _ManagedProcess, capture: PosixOutputCapture
) -> bool:
    """Return True if the leader exited ordinarily, False if stopped for the cap."""
    stopped_for_limit, stop_cancelled = await _stop_unless_exited(managed)
    if not stopped_for_limit:
        managed.release_on_exit()
    if stop_cancelled:
        await _handoff_on_cancel(capture)
        raise asyncio.CancelledError from None
    return not stopped_for_limit


async def _finish_posix_capture(capture: PosixOutputCapture) -> tuple[bool, str | None]:
    try:
        return await capture.finish_and_handoff(
            grace_seconds=_LEFTOVER_WRITER_GRACE_SECONDS
        ), None
    except DiscardHandoffError as error:
        return False, str(error)


async def _spawn_posix_managed(
    command_spec: str | list[str],
    *,
    workspace: Path,
    capture: PosixOutputCapture,
    env: dict[str, str] | None = None,
) -> _ManagedProcess:
    try:
        try:
            return await _spawn_managed(
                command_spec,
                cwd=workspace,
                env=env,
                stdout=capture.stdout_write_fd,
                stderr=capture.stderr_write_fd,
            )
        finally:
            capture.close_write_ends()
    except asyncio.CancelledError:
        await _handoff_on_cancel(capture)
        raise


async def _spawn_managed(
    command_spec: str | list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    stdout: int | IO[bytes],
    stderr: int | IO[bytes],
) -> _ManagedProcess:
    spawn_task = asyncio.create_task(
        _start_managed_process(
            command_spec, cwd=cwd, env=env, stdout=stdout, stderr=stderr
        )
    )
    try:
        return await asyncio.shield(spawn_task)
    except asyncio.CancelledError:
        if spawn_task.cancelled():
            raise
        try:
            managed, _ = await _await_task_uninterruptibly(spawn_task)
        except BaseException:
            raise asyncio.CancelledError from None
        try:
            await _stop_uninterruptibly(managed)
        finally:
            managed.close()
        raise


async def _start_managed_process(
    command_spec: str | list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    stdout: int | IO[bytes],
    stderr: int | IO[bytes],
) -> _ManagedProcess:
    if is_windows():
        argv = command_spec if isinstance(command_spec, list) else [command_spec]
        try:
            return await spawn_in_windows_job(
                argv,
                cwd=cwd,
                env=env,
                stdout=stdout,
                stderr=stderr,
                cleanup_timeout_seconds=_KILL_GRACE_SECONDS,
            )
        except FileNotFoundError as error:
            raise SandboxToolError("shell_not_found", str(error)) from error
    return await spawn_posix_process_group(
        command_spec, cwd=cwd, env=env, stdout=stdout, stderr=stderr
    )


async def _stop_uninterruptibly(
    managed: _ManagedProcess, *, force: bool = False
) -> bool:
    """Finish bounded stop cleanup even if further cancellations arrive."""
    stop_task = asyncio.create_task(
        managed.terminate(
            timeout_seconds=_KILL_GRACE_SECONDS,
            term_grace_seconds=_TERM_GRACE_SECONDS,
            force=force,
        )
        if isinstance(managed, PosixProcessGroup)
        else managed.terminate(timeout_seconds=_KILL_GRACE_SECONDS)
    )
    inner_cancelled = False
    try:
        stopped, cancelled = await _await_task_uninterruptibly(stop_task)
    except asyncio.CancelledError:
        stopped, cancelled, inner_cancelled = False, True, True
    if not stopped and isinstance(managed, PosixProcessGroup) and not managed.is_reaped:
        fallback_task = asyncio.create_task(
            managed.terminate(timeout_seconds=_KILL_GRACE_SECONDS, force=True)
        )
        _, fallback_cancelled = await _await_task_uninterruptibly(fallback_task)
        cancelled = cancelled or fallback_cancelled
    if inner_cancelled:
        raise asyncio.CancelledError
    return cancelled


async def _stop_unless_exited(managed: _ManagedProcess) -> tuple[bool, bool]:
    """Stop the live group for an output cap unless the leader already exited."""
    if not isinstance(managed, PosixProcessGroup):
        return True, await _stop_uninterruptibly(managed, force=True)

    stopped_for_limit = False

    async def _terminate_if_live() -> bool:
        nonlocal stopped_for_limit
        if managed.has_exited_unreaped():
            return True
        stopped_for_limit = True
        return await managed.terminate(
            timeout_seconds=_KILL_GRACE_SECONDS,
            term_grace_seconds=_TERM_GRACE_SECONDS,
            force=True,
        )

    stop_task = asyncio.create_task(_terminate_if_live())
    inner_cancelled = False
    try:
        stopped, cancelled = await _await_task_uninterruptibly(stop_task)
    except asyncio.CancelledError:
        stopped, cancelled, inner_cancelled = False, True, True
    if stopped_for_limit and not stopped and not managed.is_reaped:
        fallback_task = asyncio.create_task(
            managed.terminate(timeout_seconds=_KILL_GRACE_SECONDS, force=True)
        )
        _, fallback_cancelled = await _await_task_uninterruptibly(fallback_task)
        cancelled = cancelled or fallback_cancelled
    if inner_cancelled:
        raise asyncio.CancelledError
    return stopped_for_limit, cancelled


async def _await_task_uninterruptibly[T](task: asyncio.Task[T]) -> tuple[T, bool]:
    cancelled = False
    while True:
        try:
            return await asyncio.shield(task), cancelled
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True


async def _await_exit_or_limit(
    managed: _ManagedProcess,
    capture: PosixOutputCapture,
    *,
    on_exit_observed: Callable[[], None],
) -> bool:
    wait_task = asyncio.create_task(managed.wait())
    limit_task = asyncio.create_task(capture.limit_hit.wait())
    try:
        await asyncio.wait({wait_task, limit_task}, return_when=asyncio.FIRST_COMPLETED)
        if wait_task.done():
            wait_task.result()
            on_exit_observed()
            return False
        if isinstance(managed, PosixProcessGroup) and managed.has_exited_unreaped():
            on_exit_observed()
            await wait_task
            return False
        return True
    finally:
        await _cancel_and_join_uninterruptibly((wait_task, limit_task))


def _leader_exited_unreaped(managed: _ManagedProcess) -> bool:
    if not isinstance(managed, PosixProcessGroup):
        return False
    try:
        return managed.has_exited_unreaped()
    except ChildProcessError:
        return False


async def _cancel_and_join_uninterruptibly(
    tasks: tuple[asyncio.Task[object], ...],
) -> None:
    pending = [task for task in tasks if not task.done()]
    for task in pending:
        task.cancel()
    cancelled = False
    while pending:
        try:
            await asyncio.wait(pending)
        except asyncio.CancelledError:
            cancelled = True
            pending = [task for task in pending if not task.done()]
        else:
            break
    for task in tasks:
        if not task.cancelled():
            task.exception()
    if cancelled:
        raise asyncio.CancelledError


def _in_command_shell(
    command: str, command_environment: object, *, env: dict[str, str] | None = None
) -> str | list[str]:
    if (
        not isinstance(command_environment, str)
        or command_environment not in _WINDOWS_SHELLS
    ):
        raise ValueError("command_environment must be unix, git_bash, or powershell")
    if is_windows():
        try:
            return windows_command_args(
                command, _WINDOWS_SHELLS[command_environment], env=env
            )
        except FileNotFoundError as error:
            raise SandboxToolError("shell_not_found", str(error)) from error
    return (
        f"exec {shlex.quote(resolve_command_shell(env=env))} -c {shlex.quote(command)}"
    )


def _read_start_and_end(handle: IO[bytes]) -> tuple[str, bool]:
    handle.flush()
    size = os.fstat(handle.fileno()).st_size
    handle.seek(0)
    if size <= MAX_BASH_OUTPUT_BYTES:
        return handle.read(size).decode("utf-8", errors="replace"), False
    kept = MAX_BASH_OUTPUT_BYTES // 2
    start = handle.read(kept)
    handle.seek(size - kept)
    end = handle.read(kept)
    marker = f"\n[... {size - len(start) - len(end)} bytes omitted ...]\n"
    return (start + marker.encode() + end).decode("utf-8", errors="replace"), True


def _append_output_notes(
    stderr: str,
    *,
    output_limit_reached: bool,
    writers_left: bool,
    handoff_warning: str | None,
) -> str:
    notes: list[str] = []
    if output_limit_reached:
        notes.append(
            "The command was stopped: its output passed "
            f"{MAX_BASH_CAPTURED_OUTPUT_BYTES // (1024 * 1024)} MiB. Redirect it to a file, and "
            "read parts of that file with `tail` or `grep`."
        )
    if writers_left:
        notes.append(
            "A background process still writes to the command's output: it keeps running, but "
            "its further output is discarded. Redirect its output to a file, or start it with "
            "process.start, to keep it."
        )
    if handoff_warning is not None:
        notes.append(
            "A background process still writes to the command's output, but discard "
            f"handoff failed ({handoff_warning}). Its output pipe was closed."
        )
    if not notes:
        return stderr
    joined = "\n".join(notes)
    return f"{stderr}\n{joined}" if stderr else joined


__all__ = ["run_target_bash"]
