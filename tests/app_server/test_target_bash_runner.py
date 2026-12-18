"""Focused runner tests for the private async target foreground ``bash`` runner."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import errno
import json
import os
from pathlib import Path
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from types import MappingProxyType
from typing import Any, BinaryIO, Literal, cast

from mistralai.vibe.harness import sandbox_helpers
from mistralai.vibe.harness.runtime.capabilities import (
    ActionResultReporter,
    ProvidedToolInvocationSucceeded,
)
from mistralai.vibe.harness.runtime.sandbox import show_partial_results_at
from mistralai.vibe.harness.sandbox_helpers import MAX_BASH_OUTPUT_BYTES
from mistralai.vibe.harness.sandbox_helpers.partial_result_frames import (
    FRAME_INTERVAL_SECONDS,
)
from mistralai.vibe.harness.sandbox_helpers.shell import (
    windows_bash_path,
    windows_powershell_path,
)
import pytest

from tests.app_server._fd_leaks import (
    assert_no_fd_leak,
    assert_no_new_fds,
    snapshot_open_fds,
)
from tests.app_server.process.test_windows_job_process import _WindowsProcessHandle
from vibe.app_server import _posix_output_capture, _target_bash_runner
from vibe.app_server._process._posix_process_group import PosixProcessGroup
from vibe.app_server._target_bash_runner import run_target_bash


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _py(script: str, *, powershell: bool = False) -> str:
    if powershell:
        return f"& {_ps_quote(sys.executable)} -c {_ps_quote(script)}"
    return (
        f"{shlex.quote(sys.executable.replace(chr(92), '/'))} -c {shlex.quote(script)}"
    )


def _as_dict(value: object) -> dict[str, Any]:
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


async def _wait_for_file(
    path: Path, *, timeout: float = 5.0, abort_if: Callable[[], bool] | None = None
) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and (content := path.read_text(encoding="utf-8").strip()):
            return content
        if abort_if is not None and abort_if():
            raise AssertionError(f"Aborted while waiting for {path}")
        await asyncio.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {path}")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _assert_pid_dead(pid: int, *, timeout: float = 1.0) -> None:
    if callable(pidfd_open := getattr(os, "pidfd_open", None)):
        try:
            fd = pidfd_open(pid, 0)
        except ProcessLookupError:
            return
        except OSError:
            fd = None
        if isinstance(fd, int):
            try:
                assert bool(select.select([fd], [], [], timeout)[0])
                return
            finally:
                with suppress(OSError):
                    os.close(fd)
    deadline = time.monotonic() + timeout
    while _pid_alive(pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert not _pid_alive(pid)


def _sigterm_ignoring_child(pid_file: Path) -> str:
    return _py(
        "import os, pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)"
    )


class _FakeManagedProcess:
    def __init__(
        self,
        *,
        exit_code: int | None = None,
        allow_stop: bool = False,
        release_succeeds: bool = True,
    ) -> None:
        self._exit_code, self._release_succeeds = exit_code, release_succeeds
        self.returncode: int | None = None
        self.wait_started, self.stop_started, self.allow_stop = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        if allow_stop:
            self.allow_stop.set()
        self.stop_finished = self.closed = self.released = False
        self.stop_task: asyncio.Task[object] | None = None

    async def wait(self) -> int:
        self.wait_started.set()
        if self._exit_code is not None:
            self.returncode = self._exit_code
            return self._exit_code
        await asyncio.Event().wait()
        return 0

    async def terminate(self, *, timeout_seconds: float) -> bool:
        del timeout_seconds
        self.stop_task = asyncio.current_task()
        self.stop_started.set()
        await self.allow_stop.wait()
        self.returncode = -signal.SIGTERM if os.name != "nt" else 1
        self.stop_finished = True
        return True

    def close(self) -> bool:
        self.closed = True
        return True

    def release_on_exit(self) -> bool:
        self.released = True
        return self._release_succeeds


@pytest.mark.asyncio
async def test_runs_in_workspace_without_worker_thread_exit_truncation_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_thread(*_a: object, **_k: object) -> object:
        raise AssertionError("foreground bash must not occupy a worker thread")

    monkeypatch.setattr(asyncio, "to_thread", fail_thread)
    if os.name != "nt":
        loop = asyncio.get_running_loop()
        real_run_in_executor = loop.run_in_executor

        def spawn_only_executor(
            executor: Any, func: Any, *args: Any
        ) -> asyncio.Future[Any]:
            if getattr(func, "func", func) is not subprocess.Popen:
                raise AssertionError(
                    "foreground bash must not occupy a worker thread while waiting"
                )
            return real_run_in_executor(executor, func, *args)

        monkeypatch.setattr(loop, "run_in_executor", spawn_only_executor)
    ws = tmp_path / "ws"
    ws.mkdir()
    use_powershell = os.name == "nt" and windows_bash_path() is None
    cmd = _py(
        "import os, sys; print(os.getcwd()); "
        "print('stdin:' + repr(sys.stdin.read())); sys.stderr.write('warn\\n')",
        powershell=use_powershell,
    )
    ok = await run_target_bash({"workspace": str(ws), "command": cmd})
    out = _as_dict(ok.get("output"))
    assert ok["outcome"] == "succeeded" and out["returncode"] == 0
    stdout_lines = out["stdout"].splitlines()
    assert Path(stdout_lines[0]).resolve() == ws.resolve()
    assert stdout_lines[1] == "stdin:''"
    assert out["stderr"].splitlines() == ["warn"]

    failed = await run_target_bash({
        "workspace": str(ws),
        "command": _py(
            "import sys; sys.stderr.write('err'); sys.exit(7)",
            powershell=use_powershell,
        ),
    })
    assert failed["outcome"] == "failed"
    assert _as_dict(failed["failure"])["code"] == "command_failed"
    assert _as_dict(failed.get("output"))["returncode"] == 7

    req_env: dict[str, object] = (
        {"command_environment": "powershell"} if use_powershell else {}
    )
    exact = await run_target_bash({
        "workspace": str(ws),
        "command": _py(
            f"import sys; sys.stdout.write('x' * {MAX_BASH_OUTPUT_BYTES})",
            powershell=use_powershell,
        ),
        **req_env,
    })
    exact_out = _as_dict(exact.get("output"))
    assert exact["outcome"] == "succeeded" and exact_out["was_truncated"] is False
    assert exact_out["stdout"] == "x" * MAX_BASH_OUTPUT_BYTES

    filler = MAX_BASH_OUTPUT_BYTES + 200
    over_req: dict[str, object] = {
        "workspace": str(ws),
        "command": _py(
            "import sys; "
            f"sys.stdout.buffer.write(b'first\\n' + b'a' * {filler} + b'\\nlast\\n'); "
            "sys.stdout.buffer.flush()",
            powershell=use_powershell,
        ),
        **req_env,
    }
    big = await run_target_bash(over_req)
    big_out = _as_dict(big.get("output"))
    omitted = len("first\n") + filler + len("\nlast\n") - MAX_BASH_OUTPUT_BYTES
    expected_marker = f"\n[... {omitted} bytes omitted ...]\n"
    assert big["outcome"] == "succeeded" and big_out["was_truncated"] is True
    assert big_out["stdout"].startswith("first\naaa")
    assert big_out["stdout"].endswith("aaa\nlast\n")
    assert expected_marker in big_out["stdout"]
    assert len(big_out["stdout"]) == MAX_BASH_OUTPUT_BYTES + len(expected_marker)
    parity = sandbox_helpers.execute(
        "bash", cast(sandbox_helpers.SandboxToolRequest, over_req)
    )
    assert big_out == _as_dict(parity.get("output"))

    for bad_req, exc in (
        ({"command": "echo hi"}, RuntimeError),
        ({"workspace": str(ws), "command": 42}, ValueError),
        (
            {"workspace": str(ws), "command": "echo hi", "timeout_seconds": 0},
            ValueError,
        ),
        (
            {"workspace": str(ws), "command": "echo hi", "timeout_seconds": True},
            ValueError,
        ),
        (
            {"workspace": str(ws), "command": "echo hi", "command_environment": "fish"},
            ValueError,
        ),
    ):
        with pytest.raises(exc):
            await run_target_bash(bad_req)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX shell compatibility test")
async def test_posix_configured_shell_shebang_no_shebang_and_missing_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, body, marker in (
        (
            "custom.sh",
            '#!/bin/sh\nexport VIBE_SH_M=configured\nexec /bin/sh "$@"\n',
            "configured",
        ),
        (
            "no-shebang.sh",
            'export VIBE_SH_M=no_shebang\nexec /bin/sh "$@"\n',
            "no_shebang",
        ),
    ):
        shell_path = tmp_path / name
        shell_path.write_text(body, encoding="utf-8")
        shell_path.chmod(0o755)
        monkeypatch.setenv("MISTRALAI_SANDBOX_COMMAND_SHELL", str(shell_path))
        res = await run_target_bash({
            "workspace": str(tmp_path),
            "command": 'printf "%s" "$VIBE_SH_M"',
        })
        assert res["outcome"] == "succeeded"
        assert _as_dict(res.get("output"))["stdout"] == marker

    bad_shell = tmp_path / "bad-interp.sh"
    bad_shell.write_text("#!/nonexistent/vibe-missing\necho no\n", encoding="utf-8")
    bad_shell.chmod(0o755)
    monkeypatch.setenv("MISTRALAI_SANDBOX_COMMAND_SHELL", str(bad_shell))
    bad = await run_target_bash({"workspace": str(tmp_path), "command": "echo hi"})
    assert bad["outcome"] == "failed"
    assert _as_dict(bad["failure"])["code"] == "command_failed"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX timeout immediate SIGKILL test")
@pytest.mark.usefixtures("host_platform")
async def test_posix_timeout_uses_immediate_sigkill_and_stops_same_group_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    monkeypatch.setattr(_target_bash_runner, "_KILL_GRACE_SECONDS", 0.5)
    trap_marker = tmp_path / "trapped.txt"
    child_pid_file = tmp_path / "child.pid"
    stop_marker = tmp_path / "timeout_stop.flag"
    controlled_child = _controlled_sigterm_ignoring_child(child_pid_file, stop_marker)
    real_wait_for = asyncio.wait_for
    seen_timeouts: list[float | None] = []
    ready_pids: list[int] = []
    gated = False

    async def wait_for_after_child_ready(aw: Any, timeout: float | None = None) -> Any:
        nonlocal gated
        if not gated:
            gated = True
            seen_timeouts.append(timeout)
            try:
                ready_pids.append(int(await _wait_for_file(child_pid_file)))
            except BaseException:
                if hasattr(aw, "close"):
                    aw.close()
                raise
            return await real_wait_for(aw, timeout=0.05)
        return await real_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", wait_for_after_child_ready)
    cmd = (
        f"trap 'printf trapped > {shlex.quote(str(trap_marker))}' TERM; "
        f"printf 'before_timeout\\n'; "
        f"{controlled_child} & wait"
    )
    try:
        res = await run_target_bash({
            "workspace": str(tmp_path),
            "command": cmd,
            "timeout_seconds": 1,
        })
        out = _as_dict(res.get("output"))
        assert seen_timeouts == [1]
        assert len(ready_pids) == 1
        assert res["outcome"] == "failed"
        assert _as_dict(res["failure"])["code"] == "tool_timeout"
        assert (
            out["returncode"] == -signal.SIGKILL and out["stdout"] == "before_timeout\n"
        )
        assert not trap_marker.exists()
        await _assert_pid_dead(ready_pids[0])
    finally:
        stop_marker.write_text("stop", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX cancel TERM grace test")
async def test_posix_cancel_passes_half_second_term_grace_and_stops_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    seen_calls: list[tuple[float, float, bool]] = []
    real_terminate = PosixProcessGroup.terminate

    async def spy_terminate(
        self: PosixProcessGroup,
        *,
        timeout_seconds: float = 1.0,
        term_grace_seconds: float = 0.2,
        force: bool = False,
    ) -> bool:
        seen_calls.append((timeout_seconds, term_grace_seconds, force))
        return await real_terminate(
            self, timeout_seconds=timeout_seconds, term_grace_seconds=0.1, force=force
        )

    monkeypatch.setattr(PosixProcessGroup, "terminate", spy_terminate)
    child_pid_file = tmp_path / "cancel_child.pid"
    task = asyncio.create_task(
        run_target_bash({
            "workspace": str(tmp_path),
            "command": f"{_sigterm_ignoring_child(child_pid_file)} & wait",
        })
    )
    child_pid = int(await _wait_for_file(child_pid_file))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen_calls == [(1.0, 0.5, False)]
    await _assert_pid_dead(child_pid)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows runner cancel test")
@pytest.mark.parametrize("command_environment", ["git_bash", "powershell"])
async def test_stops_windows_shell_and_child_before_cancel_returns(
    tmp_path: Path, command_environment: Literal["git_bash", "powershell"]
) -> None:
    shell_path = (
        windows_powershell_path()
        if command_environment == "powershell"
        else windows_bash_path()
    )
    if shell_path is None:
        if os.environ.get("BUILDKITE") or os.environ.get("CI"):
            pytest.fail(f"{command_environment} is not installed on CI")
        pytest.skip(f"{command_environment} is not installed")

    pids_file = tmp_path / "cancel_pids.txt"
    pids_tmp = tmp_path / "cancel_pids.tmp"
    stop_marker = tmp_path / "cancel_stop.flag"
    child_script = tmp_path / "cancel_child.py"
    child_script.write_text(
        "import os, pathlib, time\n"
        f"pids = pathlib.Path({str(pids_file)!r})\n"
        f"tmp = pathlib.Path({str(pids_tmp)!r})\n"
        f"stop = pathlib.Path({str(stop_marker)!r})\n"
        "shell_pid = os.environ['VIBE_SHELL_WINPID'].strip()\n"
        'tmp.write_text(f"{shell_pid}\\n{os.getpid()}\\n", encoding="utf-8")\n'
        "os.replace(tmp, pids)\n"
        "deadline = time.monotonic() + 30.0\n"
        "while not stop.exists() and stop.parent.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n",
        encoding="utf-8",
    )
    if command_environment == "powershell":
        cmd = (
            "$env:VIBE_SHELL_WINPID = $PID; "
            f"& {_ps_quote(sys.executable)} {_ps_quote(str(child_script))}"
        )
    else:
        py_exe = shlex.quote(sys.executable.replace("\\", "/"))
        script_arg = shlex.quote(str(child_script).replace("\\", "/"))
        cmd = (
            'VIBE_SHELL_WINPID="$(<"/proc/$$/winpid")" '
            '&& [ -n "$VIBE_SHELL_WINPID" ] || exit 1; '
            f"export VIBE_SHELL_WINPID; {py_exe} {script_arg} & wait"
        )

    shell_handle: _WindowsProcessHandle | None = None
    child_handle: _WindowsProcessHandle | None = None
    observe_on_cancel = False
    observed_at_cancel: dict[str, bool] = {}

    async def _run_and_observe() -> object:
        try:
            return await run_target_bash({
                "workspace": str(tmp_path),
                "command": cmd,
                "command_environment": command_environment,
            })
        except asyncio.CancelledError:
            if observe_on_cancel:
                if shell_handle is not None:
                    observed_at_cancel["shell_exited"] = shell_handle.wait_exited(500)
                if child_handle is not None:
                    observed_at_cancel["child_exited"] = child_handle.wait_exited(500)
            raise

    task = asyncio.create_task(_run_and_observe())
    try:
        try:
            pid_lines = (
                await _wait_for_file(pids_file, timeout=10.0, abort_if=task.done)
            ).splitlines()
        except AssertionError:
            if task.done():
                outcome = task.result()
                raise AssertionError(
                    f"run_target_bash exited before child was ready: {outcome!r}"
                ) from None
            raise
        assert len(pid_lines) == 2
        shell_pid, child_pid = int(pid_lines[0].strip()), int(pid_lines[1].strip())
        assert shell_pid != child_pid
        shell_handle = _WindowsProcessHandle.open(shell_pid)
        child_handle = _WindowsProcessHandle.open(child_pid)
        assert shell_handle.wait_exited(0) is False
        assert child_handle.wait_exited(0) is False

        observe_on_cancel = True
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=5.0)
        assert task in done, "run_target_bash did not finish within 5.0s after cancel"
        with pytest.raises(asyncio.CancelledError):
            task.result()

        assert observed_at_cancel == {"shell_exited": True, "child_exited": True}
    finally:
        observe_on_cancel = False
        try:
            with suppress(OSError):
                stop_marker.write_text("stop", encoding="utf-8")
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=5.0)
        finally:
            for handle in (child_handle, shell_handle):
                if handle is not None:
                    with suppress(OSError):
                        handle.terminate_and_close()
            if not task.done():
                await asyncio.wait({task}, timeout=2.0)
            if task.done() and not task.cancelled():
                with suppress(BaseException):
                    task.exception()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX ordinary-exit helper test")
@pytest.mark.parametrize(("exit_code", "expected"), [(0, "succeeded"), (7, "failed")])
async def test_posix_ordinary_exit_preserves_detached_helper(
    tmp_path: Path, exit_code: int, expected: str
) -> None:
    assert sys.platform != "win32"
    pid_file = tmp_path / "helper.pid"
    helper = _py(
        f"import os, pathlib, time; pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)"
    )
    helper_pid: int | None = None
    try:
        res = await run_target_bash({
            "workspace": str(tmp_path),
            "command": f"{helper} </dev/null >/dev/null 2>&1 & exit {exit_code}",
        })
        helper_pid = int(await _wait_for_file(pid_file))
        assert res["outcome"] == expected
        assert _as_dict(res.get("output"))["returncode"] == exit_code
        await asyncio.sleep(0.1)
        assert _pid_alive(helper_pid)
    finally:
        if helper_pid is not None and _pid_alive(helper_pid):
            with suppress(OSError):
                os.kill(helper_pid, signal.SIGKILL)


def _controlled_sigterm_ignoring_child(pid_file: Path, stop_marker: Path) -> str:
    return _py(
        "import os, pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        f"stop = pathlib.Path({str(stop_marker)!r})\n"
        "deadline = time.monotonic() + 10.0\n"
        "while not stop.exists() and stop.parent.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
    )


def _timeout_after_child_ready(
    monkeypatch: pytest.MonkeyPatch, child_pid_file: Path
) -> list[int]:
    ready_pids: list[int] = []

    async def wait_until_ready_then_timeout(_self: PosixProcessGroup) -> int:
        ready_pids.append(int(await _wait_for_file(child_pid_file)))
        raise TimeoutError

    monkeypatch.setattr(PosixProcessGroup, "wait", wait_until_ready_then_timeout)
    return ready_pids


@pytest.mark.asyncio
@pytest.mark.usefixtures("host_platform")
@pytest.mark.skipif(os.name == "nt", reason="POSIX stop-cancel retry test")
async def test_retries_forced_terminate_before_close_when_inner_stop_cancels_after_shell_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    monkeypatch.setattr(_target_bash_runner, "_TERM_GRACE_SECONDS", 5.0)
    monkeypatch.setattr(_target_bash_runner, "_KILL_GRACE_SECONDS", 1.0)
    child_pid_file, stop_marker = tmp_path / "retry_child.pid", tmp_path / "stop.flag"
    controlled_child = _controlled_sigterm_ignoring_child(child_pid_file, stop_marker)
    real_terminate = PosixProcessGroup.terminate
    real_killpg = os.killpg
    calls: list[bool] = []
    captured: list[tuple[PosixProcessGroup, asyncio.Task[object]]] = []
    stop_started = asyncio.Event()
    suppress_first_kill = True

    async def spy_terminate(
        self: PosixProcessGroup,
        *,
        timeout_seconds: float = 1.0,
        term_grace_seconds: float = 0.2,
        force: bool = False,
    ) -> bool:
        calls.append(force)
        if not captured and (current_task := asyncio.current_task()) is not None:
            captured.append((self, current_task))
            stop_started.set()
        return await real_terminate(
            self,
            timeout_seconds=timeout_seconds,
            term_grace_seconds=term_grace_seconds,
            force=force,
        )

    def spy_killpg(pgid: int, sig: int) -> None:
        nonlocal suppress_first_kill
        if sig == signal.SIGKILL and suppress_first_kill:
            suppress_first_kill = False
            return
        real_killpg(pgid, sig)

    monkeypatch.setattr(PosixProcessGroup, "terminate", spy_terminate)
    monkeypatch.setattr(os, "killpg", spy_killpg)
    try:
        task = asyncio.create_task(
            run_target_bash({
                "workspace": str(tmp_path),
                "command": f"{controlled_child} & wait",
            })
        )
        child_pid = int(await _wait_for_file(child_pid_file))
        task.cancel()
        await asyncio.wait_for(stop_started.wait(), timeout=2.0)
        managed, stop_task = captured[0]
        await asyncio.wait_for(managed.wait(), timeout=2.0)
        stop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3.0)
        assert calls == [False, True]
        assert managed.is_reaped
        await _assert_pid_dead(child_pid)
    finally:
        stop_marker.write_text("stop", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("host_platform")
@pytest.mark.skipif(
    sys.platform != "darwin", reason="Darwin bounded timeout retry-before-close test"
)
async def test_retries_forced_terminate_before_close_when_darwin_timeout_returns_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child_pid_file, stop_marker = (
        tmp_path / "retry_to_child.pid",
        tmp_path / "retry_to_stop.flag",
    )
    controlled_child = _controlled_sigterm_ignoring_child(child_pid_file, stop_marker)
    real_terminate = PosixProcessGroup.terminate
    real_killpg = os.killpg
    seen_managed: list[PosixProcessGroup] = []
    terminate_results: list[bool] = []
    killpg_sigkills = 0

    async def spy_terminate(
        self: PosixProcessGroup,
        *,
        timeout_seconds: float = 1.0,
        term_grace_seconds: float = 0.2,
        force: bool = False,
    ) -> bool:
        seen_managed.append(self)
        step_timeout = 0.05 if not terminate_results else timeout_seconds
        res = await real_terminate(
            self,
            timeout_seconds=step_timeout,
            term_grace_seconds=term_grace_seconds,
            force=force,
        )
        terminate_results.append(res)
        return res

    def kill_only_leader_first_two_passes(pgid: int, sig: int) -> None:
        nonlocal killpg_sigkills
        if sig == signal.SIGKILL:
            killpg_sigkills += 1
            if killpg_sigkills <= 2:
                with suppress(OSError):
                    os.kill(pgid, signal.SIGKILL)
                return
        real_killpg(pgid, sig)

    ready_pids = _timeout_after_child_ready(monkeypatch, child_pid_file)
    monkeypatch.setattr(PosixProcessGroup, "terminate", spy_terminate)
    monkeypatch.setattr(os, "killpg", kill_only_leader_first_two_passes)
    try:
        res = await run_target_bash({
            "workspace": str(tmp_path),
            "command": f"{controlled_child} & wait",
        })
        assert len(ready_pids) == 1
        assert res["outcome"] == "failed"
        assert _as_dict(res["failure"])["code"] == "tool_timeout"
        assert _as_dict(res.get("output"))["returncode"] == -signal.SIGKILL
        assert terminate_results == [False, True]
        assert seen_managed and seen_managed[0].is_reaped
        await _assert_pid_dead(ready_pids[0])
    finally:
        stop_marker.write_text("stop", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("host_platform")
@pytest.mark.skipif(
    sys.platform != "darwin", reason="Darwin bounded timeout close fallback test"
)
async def test_closes_and_reaps_leader_when_darwin_timeout_terminate_returns_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child_pid_file, stop_marker = tmp_path / "to_child.pid", tmp_path / "to_stop.flag"
    controlled_child = _controlled_sigterm_ignoring_child(child_pid_file, stop_marker)
    real_terminate = PosixProcessGroup.terminate
    seen_managed: list[PosixProcessGroup] = []
    terminate_results: list[bool] = []

    async def spy_terminate(
        self: PosixProcessGroup,
        *,
        timeout_seconds: float = 1.0,
        term_grace_seconds: float = 0.2,
        force: bool = False,
    ) -> bool:
        del timeout_seconds
        seen_managed.append(self)
        res = await real_terminate(
            self,
            timeout_seconds=0.05,
            term_grace_seconds=term_grace_seconds,
            force=force,
        )
        terminate_results.append(res)
        return res

    real_killpg = os.killpg

    def kill_only_leader(pgid: int, sig: int) -> None:
        if sig == signal.SIGKILL:
            with suppress(OSError):
                os.kill(pgid, signal.SIGKILL)
            return
        real_killpg(pgid, sig)

    ready_pids = _timeout_after_child_ready(monkeypatch, child_pid_file)
    monkeypatch.setattr(PosixProcessGroup, "terminate", spy_terminate)
    monkeypatch.setattr(os, "killpg", kill_only_leader)
    try:
        res = await run_target_bash({
            "workspace": str(tmp_path),
            "command": f"{controlled_child} & wait",
        })
        assert len(ready_pids) == 1
        assert res["outcome"] == "failed"
        assert _as_dict(res["failure"])["code"] == "tool_timeout"
        assert _as_dict(res.get("output"))["returncode"] == -1
        assert terminate_results == [False, False]
        assert seen_managed and seen_managed[0].is_reaped
    finally:
        stop_marker.write_text("stop", encoding="utf-8")


@pytest.mark.usefixtures("host_platform")
@pytest.mark.skipif(os.name == "nt", reason="POSIX asyncio.run shutdown fallback test")
@pytest.mark.parametrize("trigger", ["false_return", "inner_cancel"])
def test_limits_forced_fallback_to_one_call_when_asyncio_run_shuts_down_during_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    assert sys.platform != "win32"
    shell_pid_file = tmp_path / "retry_shutdown_shell.pid"
    child_pid_file = tmp_path / "retry_shutdown_child.pid"
    stop_marker = tmp_path / "retry_shutdown_stop.flag"
    controlled_child = _controlled_sigterm_ignoring_child(child_pid_file, stop_marker)
    terminate_forces: list[bool] = []
    seen_managed: list[PosixProcessGroup] = []
    shell_pid: int | None = None
    child_pid: int | None = None
    runner_cancelled = False

    async def _shutdown_during_forced_retry() -> None:
        nonlocal shell_pid, child_pid, runner_cancelled
        retry_started = asyncio.Event()

        async def spy_terminate(
            self: PosixProcessGroup,
            *,
            timeout_seconds: float = 1.0,
            term_grace_seconds: float = 0.2,
            force: bool = False,
        ) -> bool:
            seen_managed.append(self)
            terminate_forces.append(force)
            if len(terminate_forces) == 1:
                if trigger == "inner_cancel":
                    current = asyncio.current_task()
                    assert current is not None
                    current.cancel()
                await asyncio.sleep(0)
                return False
            if len(terminate_forces) == 2:
                with suppress(OSError):
                    os.killpg(self.pid, signal.SIGKILL)
                assert child_pid is not None
                await _assert_pid_dead(child_pid)
                await asyncio.wait_for(self.wait(), timeout=2.0)
                retry_started.set()
                await asyncio.Event().wait()
            return False

        monkeypatch.setattr(PosixProcessGroup, "terminate", spy_terminate)

        async def _run_and_track() -> None:
            nonlocal runner_cancelled
            try:
                await run_target_bash({
                    "workspace": str(tmp_path),
                    "command": (
                        f"printf '%s\\n' \"$$\" > {shlex.quote(str(shell_pid_file))}; "
                        f"{controlled_child} & wait"
                    ),
                })
            except asyncio.CancelledError:
                runner_cancelled = True
                raise

        task = asyncio.create_task(_run_and_track())
        child_pid = int(await _wait_for_file(child_pid_file))
        shell_pid = int(await _wait_for_file(shell_pid_file))
        task.cancel()
        await asyncio.wait_for(retry_started.wait(), timeout=4.0)

    try:
        asyncio.run(_shutdown_during_forced_retry())
        assert runner_cancelled
        assert terminate_forces == [False, True]
        assert seen_managed and seen_managed[0].is_reaped
        assert shell_pid is not None and child_pid is not None
        asyncio.run(_assert_pid_dead(child_pid))
        asyncio.run(_assert_pid_dead(shell_pid))
    finally:
        stop_marker.write_text("stop", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("host_platform")
@pytest.mark.skipif(os.name == "nt", reason="POSIX outer-cancel retry shielding test")
@pytest.mark.parametrize("trigger", ["false_return", "inner_cancel"])
async def test_shields_forced_fallback_from_repeated_caller_cancel_on_both_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    assert sys.platform != "win32"
    child_pid_file = tmp_path / "outer_cancel_child.pid"
    stop_marker = tmp_path / "outer_cancel_stop.flag"
    controlled_child = _controlled_sigterm_ignoring_child(child_pid_file, stop_marker)
    real_terminate = PosixProcessGroup.terminate
    terminate_forces: list[bool] = []
    seen_managed: list[PosixProcessGroup] = []
    retry_started, allow_retry_finish = asyncio.Event(), asyncio.Event()
    retry_finished = False

    async def spy_terminate(
        self: PosixProcessGroup,
        *,
        timeout_seconds: float = 1.0,
        term_grace_seconds: float = 0.2,
        force: bool = False,
    ) -> bool:
        nonlocal retry_finished
        seen_managed.append(self)
        terminate_forces.append(force)
        if len(terminate_forces) == 1:
            if trigger == "inner_cancel":
                current = asyncio.current_task()
                assert current is not None
                current.cancel()
            await asyncio.sleep(0)
            return False
        retry_started.set()
        await allow_retry_finish.wait()
        result = await real_terminate(
            self,
            timeout_seconds=timeout_seconds,
            term_grace_seconds=term_grace_seconds,
            force=force,
        )
        retry_finished = True
        return result

    child_ready = asyncio.Event()
    if trigger == "false_return":

        async def wait_until_ready_then_timeout(_self: PosixProcessGroup) -> None:
            await child_ready.wait()
            raise TimeoutError

        monkeypatch.setattr(PosixProcessGroup, "wait", wait_until_ready_then_timeout)
    monkeypatch.setattr(PosixProcessGroup, "terminate", spy_terminate)
    task: asyncio.Task[object] | None = None
    try:
        task = asyncio.create_task(
            run_target_bash({
                "workspace": str(tmp_path),
                "command": f"{controlled_child} & wait",
            })
        )
        child_pid = int(await _wait_for_file(child_pid_file))
        if trigger == "inner_cancel":
            task.cancel()
        else:
            child_ready.set()
        await asyncio.wait_for(retry_started.wait(), timeout=3.0)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()
        allow_retry_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert retry_finished
        expected_first_force = trigger == "false_return"
        assert terminate_forces == [expected_first_force, True]
        assert seen_managed and seen_managed[0].is_reaped
        await _assert_pid_dead(child_pid)
    finally:
        child_ready.set()
        allow_retry_finish.set()
        stop_marker.write_text("stop", encoding="utf-8")
        if task is not None:
            if not task.done():
                task.cancel()
            with suppress(BaseException):
                await asyncio.wait_for(task, timeout=3.0)


@pytest.mark.usefixtures("host_platform")
@pytest.mark.skipif(os.name == "nt", reason="POSIX asyncio.run teardown cleanup test")
def test_stops_posix_process_group_when_asyncio_run_tears_down_after_cancel(
    tmp_path: Path,
) -> None:
    assert sys.platform != "win32"
    shell_pid_file = tmp_path / "teardown_shell.pid"
    child_pid_file = tmp_path / "teardown_child.pid"
    stop_marker = tmp_path / "teardown_stop.flag"
    shell_pid: int | None = None
    child_pid: int | None = None

    controlled_child = _controlled_sigterm_ignoring_child(child_pid_file, stop_marker)

    async def _cancel_and_return() -> None:
        nonlocal shell_pid, child_pid
        cmd = (
            f"printf '%s\\n' \"$$\" > {shlex.quote(str(shell_pid_file))}; "
            f"{controlled_child} & wait"
        )
        task = asyncio.create_task(
            run_target_bash({"workspace": str(tmp_path), "command": cmd})
        )
        child_pid = int(await _wait_for_file(child_pid_file))
        shell_pid = int(await _wait_for_file(shell_pid_file))
        task.cancel()

    try:
        asyncio.run(_cancel_and_return())
        assert shell_pid is not None and child_pid is not None
        asyncio.run(_assert_pid_dead(child_pid))
        asyncio.run(_assert_pid_dead(shell_pid))
    finally:
        stop_marker.write_text("stop", encoding="utf-8")


@pytest.mark.asyncio
async def test_cancellation_startup_double_cancel_and_inner_shield_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        monkeypatch.setattr(
            _target_bash_runner,
            "_in_command_shell",
            lambda command, _shell, **_kwargs: ["cmd", "/c", command],
        )
    before_fds = snapshot_open_fds() if os.name != "nt" else None
    spawn_started, allow_spawn = asyncio.Event(), asyncio.Event()
    current = _FakeManagedProcess(allow_stop=True)
    inner_spawn: asyncio.Task[object] | None = None

    async def start_controlled(*_a: object, **_k: object) -> _FakeManagedProcess:
        nonlocal inner_spawn
        inner_spawn = asyncio.current_task()
        spawn_started.set()
        await allow_spawn.wait()
        return current

    monkeypatch.setattr(_target_bash_runner, "_start_managed_process", start_controlled)
    t1 = asyncio.create_task(
        run_target_bash({"workspace": str(tmp_path), "command": "echo hi"})
    )
    await asyncio.wait_for(spawn_started.wait(), timeout=2.0)
    t1.cancel()
    await asyncio.sleep(0)
    allow_spawn.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t1, timeout=2.0)
    assert current.stop_finished and current.closed and not current.released

    spawn_started.clear()
    allow_spawn.clear()
    t_inner = asyncio.create_task(
        run_target_bash({"workspace": str(tmp_path), "command": "echo hi"})
    )
    await asyncio.wait_for(spawn_started.wait(), timeout=2.0)
    assert inner_spawn is not None
    inner_spawn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t_inner, timeout=2.0)

    allow_spawn.set()
    for cancel_inner_stop in (False, True):
        current = _FakeManagedProcess()
        task = asyncio.create_task(
            run_target_bash({"workspace": str(tmp_path), "command": "echo hi"})
        )
        await asyncio.wait_for(current.wait_started.wait(), timeout=2.0)
        task.cancel()
        await asyncio.wait_for(current.stop_started.wait(), timeout=2.0)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done() and current.stop_task is not None
        if cancel_inner_stop:
            current.stop_task.cancel()
        else:
            current.allow_stop.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)
        assert (
            current.closed
            and not current.released
            and (cancel_inner_stop or current.stop_finished)
        )
    if before_fds is not None:
        assert_no_new_fds(before_fds)


@pytest.mark.asyncio
async def test_windows_delegation_for_timeout_ordinary_exit_and_missing_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_target_bash_runner, "is_windows", lambda: True)
    monkeypatch.setattr(
        _target_bash_runner,
        "windows_command_args",
        lambda c, s=None, **_k: [str(s), "-c", c],
    )
    captured: list[list[str]] = []
    current = _FakeManagedProcess(allow_stop=True)

    async def fake_spawn(argv: list[str], **_k: object) -> _FakeManagedProcess:
        captured.append(argv)
        return current

    monkeypatch.setattr(_target_bash_runner, "spawn_in_windows_job", fake_spawn)

    timed = await run_target_bash({
        "workspace": str(tmp_path),
        "command": "sleep 30",
        "command_environment": "powershell",
        "timeout_seconds": 1,
    })
    assert captured == [["powershell", "-c", "sleep 30"]]
    assert timed["outcome"] == "failed"
    assert _as_dict(timed["failure"])["code"] == "tool_timeout"
    assert current.stop_finished and current.closed and not current.released

    for exit_code, release_ok, expected in (
        (0, True, "succeeded"),
        (0, False, "succeeded"),
        (7, False, "failed"),
    ):
        current = _FakeManagedProcess(exit_code=exit_code, release_succeeds=release_ok)
        res = await run_target_bash({
            "workspace": str(tmp_path),
            "command": "echo hi",
            "command_environment": "powershell",
        })
        assert res["outcome"] == expected
        assert _as_dict(res.get("output"))["returncode"] == exit_code
        assert current.released and not current.closed

    async def missing_spawn(*_a: object, **_k: object) -> object:
        raise FileNotFoundError("pwsh.exe not found")

    monkeypatch.setattr(_target_bash_runner, "spawn_in_windows_job", missing_spawn)
    res_spawn = await run_target_bash({"workspace": str(tmp_path), "command": "echo"})
    assert res_spawn["outcome"] == "failed"
    assert _as_dict(res_spawn["failure"])["code"] == "shell_not_found"

    def missing_resolve(_c: str, _s: object = None, **_k: object) -> list[str]:
        raise FileNotFoundError("no shell executable")

    monkeypatch.setattr(_target_bash_runner, "windows_command_args", missing_resolve)
    res_resolve = await run_target_bash({"workspace": str(tmp_path), "command": "echo"})
    assert res_resolve["outcome"] == "failed"
    assert _as_dict(res_resolve["failure"])["code"] == "shell_not_found"


@pytest.mark.skipif(os.name == "nt", reason="POSIX FD snapshots")
def test_fd_leak_check_ignores_closed_baseline_but_detects_reused_slot(
    tmp_path: Path,
) -> None:
    # These file handles are closed explicitly, so neither check needs GC.
    with (tmp_path / "baseline").open("wb") as baseline:
        with assert_no_fd_leak(collect_garbage=False):
            baseline.close()

    with (tmp_path / "baseline").open("wb") as baseline:
        with (
            pytest.raises(AssertionError, match="New open FDs"),
            assert_no_fd_leak(collect_garbage=False),
        ):
            with (tmp_path / "leaked").open("wb") as leaked:
                os.dup2(leaked.fileno(), baseline.fileno())


def _forbid_discard_helper(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> list[list[int]]:
    calls: list[list[int]] = []

    def _forbid(read_fds: list[int], *_a: object, **_k: object) -> object:
        calls.append(list(read_fds))
        raise AssertionError(reason)

    monkeypatch.setattr(_posix_output_capture, "launch_discard_helper", _forbid)
    return calls


def _patch_capture_open(
    monkeypatch: pytest.MonkeyPatch,
    on_open: Callable[
        [asyncio.AbstractEventLoop, _posix_output_capture.PosixOutputCapture], None
    ],
) -> None:
    real_open = _posix_output_capture.PosixOutputCapture.open

    def _wrapped(
        loop: asyncio.AbstractEventLoop, **kwargs: Any
    ) -> _posix_output_capture.PosixOutputCapture:
        capture = real_open(loop, **kwargs)
        on_open(loop, capture)
        return capture

    monkeypatch.setattr(
        _posix_output_capture.PosixOutputCapture, "open", staticmethod(_wrapped)
    )


def _kill_bg_pid(pid: int | None, pid_file: Path | None = None) -> None:
    if pid is None and pid_file is not None and pid_file.exists():
        with suppress(OSError, ValueError):
            pid = int(pid_file.read_text(encoding="utf-8").strip())
    if pid is not None and _pid_alive(pid):
        with suppress(OSError):
            os.kill(pid, signal.SIGKILL)


async def _cleanup_task(task: asyncio.Task[Any] | None) -> None:
    if task is not None and not task.done():
        task.cancel()
        with suppress(BaseException):
            await asyncio.wait_for(task, timeout=2.0)


def _write_pid_snippet(pid_file: Path) -> str:
    return (
        f"_p = pathlib.Path({str(pid_file)!r})\n"
        "_t = _p.with_suffix('.tmp')\n"
        "_t.write_text(str(os.getpid()))\n"
        "_t.replace(_p)\n"
    )


def _wait_file_snippet(
    path: Path,
    *,
    timeout: float = 5.0,
    interval: float = 0.01,
    assert_msg: str | None = None,
) -> str:
    check = f"assert _g.exists(), {assert_msg!r}\n" if assert_msg is not None else ""
    return (
        f"_g = pathlib.Path({str(path)!r})\n"
        f"_dl = time.monotonic() + {timeout}\n"
        "while not _g.exists() and time.monotonic() < _dl:\n"
        f"    time.sleep({interval})\n"
        f"{check}"
    )


def _wait_file_cmd(path: Path, *, timeout: float = 5.0) -> str:
    return _py(f"import pathlib, time\n{_wait_file_snippet(path, timeout=timeout)}")


def _epipe_probe_writer(
    pid_file: Path, go_file: Path, result_file: Path, *, setsid: bool
) -> str:
    setsid_line = "os.setsid()\n" if setsid else ""
    return _py(
        "import os, pathlib, signal, time\n"
        f"{setsid_line}"
        "signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        f"{_write_pid_snippet(pid_file)}"
        f"{_wait_file_snippet(go_file)}"
        "try:\n"
        "    view = memoryview(b'x' * (256 * 1024))\n"
        "    while view:\n"
        "        view = view[os.write(1, view):]\n"
        "    outcome = 'wrote'\n"
        "except BrokenPipeError:\n"
        "    outcome = 'epipe'\n"
        f"_r = pathlib.Path({str(result_file)!r})\n"
        "_rt = _r.with_suffix('.tmp')\n"
        "_rt.write_text(outcome)\n"
        "_rt.replace(_r)\n"
    )


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX pipe capture test")
async def test_posix_normal_eof_uses_pipes_without_tempfiles_or_discard_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = "must not create temp files or spawn discard helper"

    def forbid_tempfile(*_a: object, **_k: object) -> object:
        raise AssertionError(reason)

    monkeypatch.setattr(tempfile, "TemporaryFile", forbid_tempfile)
    _forbid_discard_helper(monkeypatch, reason)
    cmd = _py(
        "import os, stat, sys; "
        "assert stat.S_ISFIFO(os.fstat(1).st_mode); "
        "assert stat.S_ISFIFO(os.fstat(2).st_mode); "
        "print('pipe-ok'); sys.stderr.write('pipe-err\\n')"
    )
    with assert_no_fd_leak():
        res = await run_target_bash({"workspace": str(tmp_path), "command": cmd})
        out = _as_dict(res.get("output"))
        assert res["outcome"] == "succeeded" and out["returncode"] == 0
        assert out["stdout"] == "pipe-ok\n"
        assert out["stderr"] == "pipe-err\n"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX live output cap test")
async def test_posix_live_output_cap_stops_runaway_group_and_keeps_sibling_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_target_bash_runner, "_CAPTURED_OUTPUT_LIMIT_BYTES", 256 * 1024)
    child_pid_file = tmp_path / "flood.pid"
    flood = _py(
        "import os, pathlib, sys\n"
        f"{_write_pid_snippet(child_pid_file)}"
        "sys.stderr.write('sibling-before-flood\\n'); sys.stderr.flush()\n"
        "chunk = b'y' * (32 * 1024)\n"
        "while True:\n"
        "    os.write(1, chunk)\n"
    )
    with assert_no_fd_leak():
        res = await run_target_bash({
            "workspace": str(tmp_path),
            "command": f"{flood} & wait",
            "timeout_seconds": 5,
        })
        out = _as_dict(res.get("output"))
        assert res["outcome"] == "failed"
        assert _as_dict(res["failure"])["code"] == "command_failed"
        assert "sibling-before-flood" in out["stderr"]
        assert "The command was stopped: its output passed" in out["stderr"]
        assert out["was_truncated"] is True
        if child_pid_file.is_file():
            await _assert_pid_dead(
                int(child_pid_file.read_text(encoding="utf-8").strip())
            )


@pytest.mark.skipif(os.name == "nt", reason="POSIX post-exit detached writer test")
def test_posix_detached_writer_survives_host_exit_without_path(tmp_path: Path) -> None:
    ready_file = tmp_path / "writer.ready"
    release_file = tmp_path / "writer.release"
    done_file = tmp_path / "writer.done"
    pid_file = tmp_path / "writer.pid"

    child_script = tmp_path / "detached_writer.py"
    child_script.write_text(
        "import os, pathlib, stat, time\n"
        f"{_write_pid_snippet(pid_file)}"
        f"pathlib.Path({str(ready_file)!r}).write_text('ready')\n"
        f"{_wait_file_snippet(release_file, timeout=8.0, interval=0.02, assert_msg='release gate timed out')}"
        "assert stat.S_ISFIFO(os.fstat(1).st_mode), 'stdout is not a pipe'\n"
        "assert stat.S_ISFIFO(os.fstat(2).st_mode), 'stderr is not a pipe'\n"
        "chunk = b'z' * (256 * 1024)\n"
        "for fd in (1, 2):\n"
        "    for _ in range(64):\n"
        "        view = memoryview(chunk)\n"
        "        while view:\n"
        "            view = view[os.write(fd, view):]\n"
        f"pathlib.Path({str(done_file)!r}).write_text('16mib-both-ok')\n",
        encoding="utf-8",
    )
    emit_script = tmp_path / "emit_and_wait.py"
    emit_script.write_text(
        "import pathlib, sys, time\n"
        "sys.stdout.buffer.write(b'OUT_HEAD\\n' + b'a' * 90000); sys.stdout.buffer.flush()\n"
        "sys.stderr.buffer.write(b'ERR_HEAD\\n' + b'b' * 90000 + b'\\nERR_TAIL\\n'); sys.stderr.buffer.flush()\n"
        f"{_wait_file_snippet(ready_file, assert_msg='background writer did not signal ready')}"
        "sys.stdout.buffer.write(b'\\nOUT_TAIL\\n'); sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )
    host_script = tmp_path / "disposable_host.py"
    host_script.write_text(
        "import asyncio, json, shlex\n"
        "from vibe.app_server._target_bash_runner import run_target_bash\n"
        f"py = shlex.quote({str(sys.executable)!r})\n"
        f"cmd = f'{{py}} {shlex.quote(str(child_script))} & {{py}} {shlex.quote(str(emit_script))}; exit 0'\n"
        f"print(json.dumps(asyncio.run(run_target_bash({{'workspace': {str(tmp_path)!r}, 'command': cmd}}))), flush=True)\n",
        encoding="utf-8",
    )

    child_pid: int | None = None
    try:
        host = subprocess.run(
            [sys.executable, str(host_script)],
            env={**os.environ, "PATH": ""},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=6.0,
            check=True,
        )
        res = _as_dict(json.loads(host.stdout))
        out = _as_dict(res.get("output"))
        assert res["outcome"] == "succeeded" and out["returncode"] == 0
        assert out["was_truncated"] is True
        assert "OUT_HEAD" in out["stdout"] and "OUT_TAIL" in out["stdout"]
        assert "ERR_HEAD" in out["stderr"] and "ERR_TAIL" in out["stderr"]
        assert (
            "A background process still writes to the command's output" in out["stderr"]
        )

        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _pid_alive(child_pid)
        release_file.write_text("go", encoding="utf-8")
        assert asyncio.run(_wait_for_file(done_file)) == "16mib-both-ok"
        asyncio.run(_assert_pid_dead(child_pid, timeout=2.0))
    finally:
        release_file.write_text("go", encoding="utf-8")
        _kill_bg_pid(child_pid, pid_file)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGTERM trap drain test")
@pytest.mark.parametrize("cross_live_cap", [False, True])
async def test_posix_cancel_drains_sigterm_trap_output_without_deadlock(
    tmp_path: Path, cross_live_cap: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if cross_live_cap:
        monkeypatch.setattr(
            _target_bash_runner, "_CAPTURED_OUTPUT_LIMIT_BYTES", 64 * 1024
        )
        monkeypatch.setattr(_target_bash_runner, "_TERM_GRACE_SECONDS", 0.5)
    ready_file, done_file = tmp_path / "trap.ready", tmp_path / "trap.done"
    trap_bytes = 256 * 1024 if cross_live_cap else 192 * 1024
    prefill = "_write_all(1, b'p' * (80 * 1024))\n" if cross_live_cap else ""
    trap_script = _py(
        "import os, pathlib, signal, time\n"
        "def _write_all(fd: int, data: bytes) -> None:\n"
        "    view = memoryview(data)\n"
        "    while view:\n"
        "        view = view[os.write(fd, view):]\n"
        "def _on_term(_signum, _frame):\n"
        f"    _write_all(1, b'o' * {trap_bytes}); _write_all(2, b'e' * {trap_bytes})\n"
        f"    pathlib.Path({str(done_file)!r}).write_text('drained')\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, _on_term)\n"
        f"pathlib.Path({str(ready_file)!r}).write_text('armed')\n"
        f"{prefill}time.sleep(30)\n"
    )
    runner_task: asyncio.Task[object] | None = None
    limit_cancelled = False
    if cross_live_cap:

        def _hook_limit(
            _loop: asyncio.AbstractEventLoop,
            capture: _posix_output_capture.PosixOutputCapture,
        ) -> None:
            real_set = capture.limit_hit.set

            def set_and_cancel() -> None:
                nonlocal limit_cancelled
                if not limit_cancelled and runner_task is not None:
                    limit_cancelled = True
                    runner_task.cancel()
                real_set()

            monkeypatch.setattr(capture.limit_hit, "set", set_and_cancel)

        _patch_capture_open(monkeypatch, _hook_limit)

    with assert_no_fd_leak():
        task = asyncio.create_task(
            run_target_bash({"workspace": str(tmp_path), "command": trap_script})
        )
        runner_task = task
        try:
            if not cross_live_cap:
                await _wait_for_file(ready_file, abort_if=task.done)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2.0)
        finally:
            await _cleanup_task(task)
        if cross_live_cap:
            assert limit_cancelled
        assert (
            done_file.is_file() and done_file.read_text(encoding="utf-8") == "drained"
        )


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX termination drain re-arm fault test")
async def test_posix_cancel_stops_group_when_termination_drain_rearm_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_target_bash_runner, "_CAPTURED_OUTPUT_LIMIT_BYTES", 64 * 1024)
    monkeypatch.setattr(_target_bash_runner, "_TERM_GRACE_SECONDS", 0.2)
    pid_file = tmp_path / "rearm_fail.pid"
    script = _py(
        "import os, pathlib, time\n"
        f"{_write_pid_snippet(pid_file)}"
        "view = memoryview(b'p' * (80 * 1024))\n"
        "while view:\n"
        "    view = view[os.write(1, view):]\n"
        "time.sleep(30)\n"
    )
    runner_task: asyncio.Task[object] | None = None
    rearm_failed = cancel_requested = False

    def _hook_fail_rearm(
        loop: asyncio.AbstractEventLoop,
        capture: _posix_output_capture.PosixOutputCapture,
    ) -> None:
        real_set = capture.limit_hit.set

        def failing_add_reader(*_a: object, **_k: object) -> None:
            nonlocal rearm_failed
            rearm_failed = True
            raise OSError(errno.ENOMEM, "simulated add_reader failure")

        def set_and_cancel() -> None:
            nonlocal cancel_requested
            if not cancel_requested and runner_task is not None:
                cancel_requested = True
                monkeypatch.setattr(loop, "add_reader", failing_add_reader)
                runner_task.cancel()
            real_set()

        monkeypatch.setattr(capture.limit_hit, "set", set_and_cancel)

    _patch_capture_open(monkeypatch, _hook_fail_rearm)
    child_pid: int | None = None
    with assert_no_fd_leak():
        task = asyncio.create_task(
            run_target_bash({"workspace": str(tmp_path), "command": f"exec {script}"})
        )
        runner_task = task
        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=3.0)
            assert rearm_failed
            child_pid = int(await _wait_for_file(pid_file))
            assert not _pid_alive(child_pid)
        finally:
            await _cleanup_task(task)
            _kill_bg_pid(child_pid, pid_file)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX handoff failure warning test")
async def test_posix_handoff_failure_returns_bounded_result_with_warning_and_no_fd_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_target_bash_runner, "_LEFTOVER_WRITER_GRACE_SECONDS", 0.05)
    pid_file, stop_file = tmp_path / "bg.pid", tmp_path / "bg.stop"
    bg = _py(
        "import os, pathlib, time\n"
        f"{_write_pid_snippet(pid_file)}"
        f"{_wait_file_snippet(stop_file, interval=0.02)}"
    )
    shell_ready_file = tmp_path / "shell.ready"
    real_popen = subprocess.Popen

    def popen_or_emfile(*args: Any, **kwargs: Any) -> Any:
        if shell_ready_file.exists():
            raise OSError(errno.EMFILE, "Too many open files")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen_or_emfile)

    bg_pid: int | None = None
    with assert_no_fd_leak():
        try:
            res = await run_target_bash({
                "workspace": str(tmp_path),
                "command": f"printf 'before-fail\\n'; {bg} & printf ready > shell.ready; exit 0",
            })
            out = _as_dict(res.get("output"))
            assert res["outcome"] == "succeeded" and out["returncode"] == 0
            assert out["stdout"] == "before-fail\n"
            assert "discard handoff failed" in out["stderr"]
            assert "Too many open files" in out["stderr"]
            if pid_file.is_file():
                bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
        finally:
            stop_file.write_text("stop", encoding="utf-8")
            _kill_bg_pid(bg_pid, pid_file)


def _spy_posix_terminate(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    real_terminate = PosixProcessGroup.terminate
    terminate_calls: list[bool] = []

    async def spy_terminate(
        self: PosixProcessGroup,
        *,
        timeout_seconds: float = 1.0,
        term_grace_seconds: float = 0.2,
        force: bool = False,
    ) -> bool:
        terminate_calls.append(force)
        return await real_terminate(
            self,
            timeout_seconds=timeout_seconds,
            term_grace_seconds=term_grace_seconds,
            force=force,
        )

    monkeypatch.setattr(PosixProcessGroup, "terminate", spy_terminate)
    return terminate_calls


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX exit/limit race & post-exit flood")
@pytest.mark.parametrize(
    ("mode", "limit_bytes", "grace_seconds", "chunks_32k"),
    [
        ("exit_limit_race", 64 * 1024, 0.05, 3),
        ("post_exit_grace_flood", 128 * 1024, 0.2, 10),
    ],
)
async def test_posix_exit_limit_race_or_post_exit_flood_preserves_detached_writer(
    tmp_path: Path,
    mode: str,
    limit_bytes: int,
    grace_seconds: float,
    chunks_32k: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        _target_bash_runner, "_CAPTURED_OUTPUT_LIMIT_BYTES", limit_bytes
    )
    monkeypatch.setattr(
        _target_bash_runner, "_LEFTOVER_WRITER_GRACE_SECONDS", grace_seconds
    )
    terminate_calls = _spy_posix_terminate(monkeypatch)
    seen_groups: list[PosixProcessGroup] = []
    if mode == "exit_limit_race":
        real_spawn = _target_bash_runner.spawn_posix_process_group

        async def spawn_without_async_exit_callback(
            *args: Any, **kwargs: Any
        ) -> PosixProcessGroup:
            group = await real_spawn(*args, **kwargs)
            seen_groups.append(group)
            if group._exit_desc is not None:
                # Detach the event-loop callback so exit stays unlatched until
                # has_exited_unreaped() probes the live OS descriptor directly.
                asyncio.get_running_loop().remove_reader(group._exit_desc.fd)
            return group

        monkeypatch.setattr(
            _target_bash_runner,
            "spawn_posix_process_group",
            spawn_without_async_exit_callback,
        )

    pid_file, stop_file = tmp_path / f"{mode}.pid", tmp_path / f"{mode}.stop"
    bg = _py(
        "import os, pathlib, sys, time\n"
        f"{_write_pid_snippet(pid_file)}"
        "time.sleep(0.05)\n"
        "chunk = b'z' * (32 * 1024)\n"
        f"for _ in range({chunks_32k}):\n"
        "    sys.stdout.buffer.write(chunk); sys.stdout.buffer.flush()\n"
        f"{_wait_file_snippet(stop_file, interval=0.02)}"
    )
    bg_pid: int | None = None
    try:
        res = await run_target_bash({
            "workspace": str(tmp_path),
            "command": f"{bg} & exit 0",
        })
        out = _as_dict(res.get("output"))
        if mode == "exit_limit_race":
            assert len(seen_groups) == 1
        assert res["outcome"] == "succeeded" and out["returncode"] == 0
        assert terminate_calls == []
        assert "The command was stopped: its output passed" not in out["stderr"]
        assert (
            "A background process still writes to the command's output" in out["stderr"]
        )
        bg_pid = int(await _wait_for_file(pid_file))
        assert _pid_alive(bg_pid)
    finally:
        stop_file.write_text("stop", encoding="utf-8")
        _kill_bg_pid(bg_pid, pid_file)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX exit waiter cleanup test")
@pytest.mark.parametrize("mode", ["repeated_cancel", "deadline"])
async def test_posix_cancel_or_deadline_during_exit_waiter_cleanup_joins_and_propagates(
    tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiter_settled = asyncio.Event()
    terminate_calls = _spy_posix_terminate(monkeypatch)
    runner_task: asyncio.Task[object] | None = None

    def _hook_waiter_cleanup(
        _loop: asyncio.AbstractEventLoop,
        capture: _posix_output_capture.PosixOutputCapture,
    ) -> None:
        real_wait = capture.limit_hit.wait

        async def wait_and_trigger_on_cleanup() -> bool:
            try:
                return await real_wait()
            except asyncio.CancelledError:
                if mode == "repeated_cancel":
                    assert runner_task is not None
                    for _ in range(2):
                        runner_task.cancel()
                        await asyncio.sleep(0.02)
                else:
                    await asyncio.sleep(1.15)
                waiter_settled.set()
                raise

        monkeypatch.setattr(capture.limit_hit, "wait", wait_and_trigger_on_cleanup)

    _patch_capture_open(monkeypatch, _hook_waiter_cleanup)

    pid_file = tmp_path / "cleanup_cancel.pid"
    go_file = tmp_path / "cleanup_cancel.go"
    survived_file = tmp_path / "cleanup_cancel.survived"
    bg = _py(
        "import os, pathlib, sys, time\n"
        f"{_write_pid_snippet(pid_file)}"
        f"{_wait_file_snippet(go_file)}"
        "sys.stdout.buffer.write(b'y' * (256 * 1024)); sys.stdout.buffer.flush()\n"
        f"pathlib.Path({str(survived_file)!r}).write_text('survived')\n"
    )
    bg_pid: int | None = None
    with assert_no_fd_leak():
        try:
            if mode == "deadline":
                res = await run_target_bash({
                    "workspace": str(tmp_path),
                    "command": f"{bg} & printf 'ok\\n'",
                    "timeout_seconds": 1,
                })
                out = _as_dict(res.get("output"))
                assert res["outcome"] == "succeeded" and out["returncode"] == 0
                assert "ok" in out["stdout"]
            else:
                task = asyncio.create_task(
                    run_target_bash({"workspace": str(tmp_path), "command": f"{bg} &"})
                )
                runner_task = task
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=3.0)
            assert waiter_settled.is_set()
            assert terminate_calls == []
            bg_pid = int(await _wait_for_file(pid_file))
            assert _pid_alive(bg_pid)
            go_file.write_text("go", encoding="utf-8")
            assert await _wait_for_file(survived_file) == "survived"
        finally:
            go_file.write_text("go", encoding="utf-8")
            await _cleanup_task(runner_task)
            _kill_bg_pid(bg_pid, pid_file)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX late exit probe race test")
@pytest.mark.parametrize(
    "interrupt", ["cancel_in_stop_probe", "deadline_after_exit_probe"]
)
async def test_posix_late_exit_probe_cancel_or_deadline_preserves_surviving_writer(
    tmp_path: Path, interrupt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_target_bash_runner, "_CAPTURED_OUTPUT_LIMIT_BYTES", 64 * 1024)
    real_probe = PosixProcessGroup.has_exited_unreaped
    probe_calls = 0
    terminate_calls = _spy_posix_terminate(monkeypatch)
    runner_task: asyncio.Task[object] | None = None
    wait_parked = asyncio.Event()
    seen_groups: list[PosixProcessGroup] = []

    shell_exit_file = tmp_path / "late_shell.exit"
    bg_flood_file = tmp_path / "late_bg.flood"
    pid_file = tmp_path / "late.pid"
    go_file = tmp_path / "late.go"
    survived_file = tmp_path / "late.survived"

    async def park_wait(self: PosixProcessGroup) -> None:
        seen_groups.append(self)
        wait_parked.set()
        await asyncio.Future()

    monkeypatch.setattr(PosixProcessGroup, "wait", park_wait)
    if interrupt == "cancel_in_stop_probe":

        def probe_late_and_cancel(self: PosixProcessGroup) -> bool:
            nonlocal probe_calls
            probe_calls += 1
            if probe_calls == 1:
                return False
            assert real_probe(self) is True
            assert runner_task is not None
            runner_task.cancel()
            return True

        monkeypatch.setattr(
            PosixProcessGroup, "has_exited_unreaped", probe_late_and_cancel
        )

    bg = _py(
        "import os, pathlib, sys, time\n"
        f"{_write_pid_snippet(pid_file)}"
        f"{_wait_file_snippet(bg_flood_file)}"
        "sys.stdout.buffer.write(b'x' * (96 * 1024)); sys.stdout.buffer.flush()\n"
        f"{_wait_file_snippet(go_file)}"
        "sys.stdout.buffer.write(b'y' * (256 * 1024)); sys.stdout.buffer.flush()\n"
        f"pathlib.Path({str(survived_file)!r}).write_text('survived')\n"
    )
    shell_wait = _wait_file_cmd(shell_exit_file)

    async def coordinate_cap_after_exit() -> None:
        await asyncio.wait_for(wait_parked.wait(), timeout=2.0)
        shell_exit_file.write_text("exit", encoding="utf-8")
        group = seen_groups[0]
        deadline = time.monotonic() + 2.0
        while not real_probe(group) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert real_probe(group) is True
        bg_flood_file.write_text("flood", encoding="utf-8")

    bg_pid: int | None = None
    coord_task: asyncio.Task[None] | None = None
    with assert_no_fd_leak():
        try:
            coord_task = asyncio.create_task(coordinate_cap_after_exit())
            request: dict[str, object] = {
                "workspace": str(tmp_path),
                "command": f"{bg} & {shell_wait}",
            }
            if interrupt == "cancel_in_stop_probe":
                runner_task = asyncio.create_task(run_target_bash(request))
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(runner_task, timeout=3.0)
                await asyncio.wait_for(coord_task, timeout=2.0)
                assert probe_calls >= 2
            else:
                request["timeout_seconds"] = 1
                res = await run_target_bash(request)
                await asyncio.wait_for(coord_task, timeout=2.0)
                out = _as_dict(res.get("output"))
                assert res["outcome"] == "succeeded" and out["returncode"] == 0
            assert terminate_calls == []
            bg_pid = int(await _wait_for_file(pid_file))
            assert _pid_alive(bg_pid)
            go_file.write_text("go", encoding="utf-8")
            assert await _wait_for_file(survived_file, timeout=2.0) == "survived"
        finally:
            shell_exit_file.write_text("exit", encoding="utf-8")
            bg_flood_file.write_text("flood", encoding="utf-8")
            go_file.write_text("go", encoding="utf-8")
            await _cleanup_task(coord_task)
            await _cleanup_task(runner_task)
            _kill_bg_pid(bg_pid, pid_file)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX setsid abnormal-stop test")
@pytest.mark.parametrize("stop_reason", ["timeout", "cancel", "cap_stop"])
async def test_posix_abnormal_stop_preserves_setsid_writer_via_discard_helper(
    tmp_path: Path, stop_reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if stop_reason == "cap_stop":
        monkeypatch.setattr(
            _target_bash_runner, "_CAPTURED_OUTPUT_LIMIT_BYTES", 64 * 1024
        )
    pid_file = tmp_path / "setsid.pid"
    go_file = tmp_path / "setsid.go"
    result_file = tmp_path / "setsid.result"
    setsid_writer = _epipe_probe_writer(pid_file, go_file, result_file, setsid=True)
    if stop_reason == "cap_stop":
        wait_ready = _wait_file_cmd(pid_file)
        flood = _py(
            "import sys, time; "
            "sys.stdout.buffer.write(b'f' * (256 * 1024)); sys.stdout.buffer.flush(); "
            "time.sleep(5)"
        )
        command = f"{setsid_writer} & {wait_ready}; {flood}"
    else:
        command = f"{setsid_writer} & sleep 5"

    setsid_pid: int | None = None
    runner_task: asyncio.Task[object] | None = None
    with assert_no_fd_leak():
        try:
            if stop_reason == "cancel":
                runner_task = asyncio.create_task(
                    run_target_bash({"workspace": str(tmp_path), "command": command})
                )
                setsid_pid = int(await _wait_for_file(pid_file))
                runner_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(runner_task, timeout=3.0)
            else:
                request: dict[str, object] = {
                    "workspace": str(tmp_path),
                    "command": command,
                }
                if stop_reason == "timeout":
                    request["timeout_seconds"] = 3
                res = await run_target_bash(request)
                out = _as_dict(res.get("output"))
                assert res["outcome"] == "failed"
                assert (
                    "A background process still writes to the command's output"
                    in out["stderr"]
                )
                if stop_reason == "timeout":
                    assert _as_dict(res["failure"])["code"] == "tool_timeout"
                else:
                    assert "The command was stopped: its output passed" in out["stderr"]
                setsid_pid = int(await _wait_for_file(pid_file))

            assert _pid_alive(setsid_pid)
            go_file.write_text("go", encoding="utf-8")
            assert await _wait_for_file(result_file) == "wrote"
        finally:
            go_file.write_text("go", encoding="utf-8")
            await _cleanup_task(runner_task)
            _kill_bg_pid(setsid_pid, pid_file)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX abnormal-stop EOF test")
@pytest.mark.parametrize("stop_reason", ["timeout", "cancel", "cap_stop"])
async def test_posix_abnormal_stop_without_surviving_writer_skips_discard_helper(
    tmp_path: Path, stop_reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if stop_reason == "cap_stop":
        monkeypatch.setattr(
            _target_bash_runner, "_CAPTURED_OUTPUT_LIMIT_BYTES", 64 * 1024
        )
    helper_calls = _forbid_discard_helper(
        monkeypatch, "discard helper must not launch when killed group reaches EOF"
    )
    ready_file = tmp_path / "live.ready"
    if stop_reason == "cap_stop":
        command = _py(
            "import sys, time; "
            "sys.stdout.buffer.write(b'f' * (256 * 1024)); sys.stdout.buffer.flush(); "
            "time.sleep(5)"
        )
    elif stop_reason == "cancel":
        command = _py(
            "import pathlib, time; "
            f"pathlib.Path({str(ready_file)!r}).write_text('ready'); "
            "time.sleep(5)"
        )
    else:
        command = "printf 'before-timeout\\n'; sleep 5"

    runner_task: asyncio.Task[object] | None = None
    with assert_no_fd_leak():
        try:
            if stop_reason == "cancel":
                runner_task = asyncio.create_task(
                    run_target_bash({"workspace": str(tmp_path), "command": command})
                )
                await _wait_for_file(ready_file, abort_if=runner_task.done)
                runner_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(runner_task, timeout=3.0)
            else:
                request: dict[str, object] = {
                    "workspace": str(tmp_path),
                    "command": command,
                }
                if stop_reason == "timeout":
                    request["timeout_seconds"] = 1
                res = await run_target_bash(request)
                out = _as_dict(res.get("output"))
                assert res["outcome"] == "failed"
                assert (
                    "A background process still writes to the command's output"
                    not in out["stderr"]
                )
                if stop_reason == "timeout":
                    assert _as_dict(res["failure"])["code"] == "tool_timeout"
                    assert out["stdout"] == "before-timeout\n"
                else:
                    assert "The command was stopped: its output passed" in out["stderr"]
            assert helper_calls == []
        finally:
            await _cleanup_task(runner_task)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX true deadline late-exit test")
async def test_posix_true_deadline_with_unreaped_exited_leader_releases_without_signaling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminate_calls = _spy_posix_terminate(monkeypatch)

    async def park_wait(_self: PosixProcessGroup) -> None:
        await asyncio.Future()

    monkeypatch.setattr(PosixProcessGroup, "wait", park_wait)

    pid_file = tmp_path / "late_timeout.pid"
    go_file = tmp_path / "late_timeout.go"
    result_file = tmp_path / "late_timeout.result"
    same_group_writer = _epipe_probe_writer(
        pid_file, go_file, result_file, setsid=False
    )
    writer_pid: int | None = None
    with assert_no_fd_leak():
        try:
            res = await run_target_bash({
                "workspace": str(tmp_path),
                "command": f"{same_group_writer} & exit 0",
                "timeout_seconds": 1,
            })
            out = _as_dict(res.get("output"))
            assert res["outcome"] == "failed"
            assert _as_dict(res["failure"])["code"] == "tool_timeout"
            assert out["returncode"] == 0
            assert (
                "A background process still writes to the command's output"
                in out["stderr"]
            )
            assert terminate_calls == []
            writer_pid = int(await _wait_for_file(pid_file))
            assert _pid_alive(writer_pid)
            go_file.write_text("go", encoding="utf-8")
            assert await _wait_for_file(result_file) == "wrote"
        finally:
            go_file.write_text("go", encoding="utf-8")
            _kill_bg_pid(writer_pid, pid_file)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX startup cancellation test")
@pytest.mark.parametrize("case", ["surviving_writer", "no_survivor", "spawn_error"])
async def test_posix_startup_cancel_hands_off_survivor_and_skips_helper_on_eof_or_spawn_error(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_start = _target_bash_runner._start_managed_process
    pid_file = tmp_path / "startup.pid"
    go_file = tmp_path / "startup.go"
    result_file = tmp_path / "startup.result"
    setsid_pid: int | None = None
    runner_task: asyncio.Task[object] | None = None
    helper_calls: list[list[int]] = []

    if case == "spawn_error":
        helper_calls = _forbid_discard_helper(
            monkeypatch, "discard helper must not launch when spawn fails"
        )

        async def fail_start(
            *_args: object, **_kwargs: object
        ) -> _target_bash_runner._ManagedProcess:
            raise OSError("spawn failed")

        monkeypatch.setattr(_target_bash_runner, "_start_managed_process", fail_start)
        with assert_no_fd_leak():
            with pytest.raises(OSError, match="spawn failed"):
                await run_target_bash({"workspace": str(tmp_path), "command": "echo x"})
        assert helper_calls == []
        return

    if case == "no_survivor":
        helper_calls = _forbid_discard_helper(
            monkeypatch,
            "discard helper must not launch on startup cancel when pipes reach EOF",
        )
        command = "exec sleep 5"
    else:
        setsid_writer = _epipe_probe_writer(pid_file, go_file, result_file, setsid=True)
        command = f"{setsid_writer} & sleep 5"

    spawn_ready, allow_return = asyncio.Event(), asyncio.Event()

    async def start_and_pause(*a: Any, **k: Any) -> _target_bash_runner._ManagedProcess:
        managed = await real_start(*a, **k)
        if case == "surviving_writer":
            await _wait_for_file(pid_file)
        spawn_ready.set()
        await allow_return.wait()
        return managed

    monkeypatch.setattr(_target_bash_runner, "_start_managed_process", start_and_pause)
    with assert_no_fd_leak():
        try:
            runner_task = asyncio.create_task(
                run_target_bash({"workspace": str(tmp_path), "command": command})
            )
            await asyncio.wait_for(spawn_ready.wait(), timeout=3.0)
            runner_task.cancel()
            await asyncio.sleep(0)
            allow_return.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(runner_task, timeout=3.0)
            if case == "surviving_writer":
                setsid_pid = int(await _wait_for_file(pid_file))
                assert _pid_alive(setsid_pid)
                go_file.write_text("go", encoding="utf-8")
                assert await _wait_for_file(result_file) == "wrote"
            else:
                assert helper_calls == []
        finally:
            allow_return.set()
            go_file.write_text("go", encoding="utf-8")
            await _cleanup_task(runner_task)
            _kill_bg_pid(setsid_pid, pid_file)


def _patch_fake_windows_runner(
    monkeypatch: pytest.MonkeyPatch,
    managed: _FakeManagedProcess,
    *,
    stdout_bytes: bytes = b"",
    stderr_bytes: bytes = b"",
    captured_env: list[object] | None = None,
) -> None:
    monkeypatch.setattr(_target_bash_runner, "is_windows", lambda: True)
    monkeypatch.setattr(_target_bash_runner, "_CAPTURED_OUTPUT_LIMIT_BYTES", 1024)

    seen = [] if captured_env is None else captured_env
    monkeypatch.setattr(
        _target_bash_runner,
        "windows_command_args",
        lambda c, s=None, *, env=None: seen.append(env) or [str(s), "-c", c],
    )

    async def fake_spawn(
        argv: list[str], *, stdout: BinaryIO, stderr: BinaryIO, **kwargs: object
    ) -> _FakeManagedProcess:
        del argv
        seen.append(kwargs.get("env"))
        for stream, data in ((stdout, stdout_bytes), (stderr, stderr_bytes)):
            if data:
                stream.write(data)
                stream.flush()
        return managed

    monkeypatch.setattr(_target_bash_runner, "spawn_in_windows_job", fake_spawn)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stream", "command_environment"),
    [("stdout", "powershell"), ("stderr", "git_bash")],
)
async def test_stops_windows_command_when_live_output_exceeds_cap(
    tmp_path: Path,
    stream: Literal["stdout", "stderr"],
    command_environment: Literal["git_bash", "powershell"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = _FakeManagedProcess(allow_stop=True)
    _patch_fake_windows_runner(
        monkeypatch,
        managed,
        stdout_bytes=b"x" * 1025 if stream == "stdout" else b"sibling-note\n",
        stderr_bytes=b"sibling-note\n" if stream == "stdout" else b"x" * 1025,
    )

    res = await asyncio.wait_for(
        run_target_bash({
            "workspace": str(tmp_path),
            "command": "noisy",
            "command_environment": command_environment,
            "timeout_seconds": 30,
        }),
        timeout=3.0,
    )

    out = _as_dict(res.get("output"))
    assert res["outcome"] == "failed"
    assert _as_dict(res["failure"])["code"] == "command_failed"
    assert "The command was stopped: its output passed 64 MiB." in out["stderr"]
    if stream == "stdout":
        assert "sibling-note" in out["stderr"]
        assert out["stdout"] == "x" * 1025
    else:
        assert out["stdout"] == "sibling-note\n"
        assert "x" * 1025 in out["stderr"]
    assert managed.stop_finished and managed.closed and not managed.released


@pytest.mark.asyncio
async def test_completes_windows_command_when_output_reaches_cap_without_exceeding_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _DelayedExitProcess(_FakeManagedProcess):
        async def wait(self) -> int:
            self.wait_started.set()
            await asyncio.sleep(0.04)
            self.returncode = 0
            return 0

    managed = _DelayedExitProcess(allow_stop=True)
    _patch_fake_windows_runner(
        monkeypatch, managed, stdout_bytes=b"a" * 1024, stderr_bytes=b"b" * 1024
    )

    res = await run_target_bash({
        "workspace": str(tmp_path),
        "command": "bounded",
        "command_environment": "powershell",
        "timeout_seconds": 5,
    })

    out = _as_dict(res.get("output"))
    assert res["outcome"] == "succeeded"
    assert out["returncode"] == 0
    assert out["stdout"] == "a" * 1024
    assert out["stderr"] == "b" * 1024
    assert "The command was stopped: its output passed" not in out["stderr"]
    assert managed.released and not managed.closed and not managed.stop_finished


@pytest.mark.asyncio
async def test_preserves_windows_ordinary_exit_when_returncode_observed_before_wait_wakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = _FakeManagedProcess(allow_stop=True)
    managed.returncode = 0
    _patch_fake_windows_runner(monkeypatch, managed, stdout_bytes=b"x" * 1025)

    res = await asyncio.wait_for(
        run_target_bash({
            "workspace": str(tmp_path),
            "command": "exited-before-wake",
            "command_environment": "powershell",
            "timeout_seconds": 5,
        }),
        timeout=3.0,
    )

    out = _as_dict(res.get("output"))
    assert res["outcome"] == "succeeded"
    assert out["returncode"] == 0
    assert "The command was stopped: its output passed" not in out["stderr"]
    assert managed.released and not managed.closed and not managed.stop_finished


@pytest.mark.asyncio
async def test_propagates_cancel_and_stops_windows_command_during_output_cap_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = _FakeManagedProcess(allow_stop=False)
    _patch_fake_windows_runner(monkeypatch, managed, stdout_bytes=b"x" * 1025)

    runner_task = asyncio.create_task(
        run_target_bash({
            "workspace": str(tmp_path),
            "command": "noisy",
            "command_environment": "git_bash",
            "timeout_seconds": 30,
        })
    )
    try:
        await asyncio.wait_for(managed.stop_started.wait(), timeout=3.0)
        runner_task.cancel()
        await asyncio.sleep(0)
        assert not runner_task.done()
        managed.allow_stop.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner_task, timeout=3.0)
        assert managed.stop_finished and managed.closed and not managed.released
    finally:
        managed.allow_stop.set()
        await _cleanup_task(runner_task)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows live cap test")
@pytest.mark.parametrize("command_environment", ["git_bash", "powershell"])
async def test_stops_native_windows_command_and_child_when_live_output_exceeds_cap(
    tmp_path: Path,
    command_environment: Literal["git_bash", "powershell"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shell_path = (
        windows_powershell_path()
        if command_environment == "powershell"
        else windows_bash_path()
    )
    if shell_path is None:
        if os.environ.get("BUILDKITE") or os.environ.get("CI"):
            pytest.fail(f"{command_environment} is not installed on CI")
        pytest.skip(f"{command_environment} is not installed")

    monkeypatch.setattr(_target_bash_runner, "_CAPTURED_OUTPUT_LIMIT_BYTES", 64 * 1024)
    pid_file = tmp_path / "cap_child.pid"
    go_file = tmp_path / "cap_go.flag"
    stop_marker = tmp_path / "cap_stop.flag"
    child_script = tmp_path / "cap_child.py"
    child_script.write_text(
        "import os, pathlib, sys, time\n"
        f"{_write_pid_snippet(pid_file)}"
        f"go = pathlib.Path({str(go_file)!r})\n"
        f"stop = pathlib.Path({str(stop_marker)!r})\n"
        "deadline = time.monotonic() + 20.0\n"
        "while not go.exists() and not stop.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "if not go.exists():\n"
        "    raise SystemExit(0)\n"
        "sys.stderr.buffer.write(b'sibling-err\\n')\n"
        "sys.stderr.buffer.flush()\n"
        "sys.stdout.buffer.write(b'w' * (256 * 1024))\n"
        "sys.stdout.buffer.flush()\n"
        "while not stop.exists() and stop.parent.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n",
        encoding="utf-8",
    )
    if command_environment == "powershell":
        cmd = f"& {_ps_quote(sys.executable)} {_ps_quote(str(child_script))}"
    else:
        py_exe = shlex.quote(sys.executable.replace("\\", "/"))
        script_arg = shlex.quote(str(child_script).replace("\\", "/"))
        cmd = f"{py_exe} {script_arg} & wait"

    child_handle: _WindowsProcessHandle | None = None
    runner_task = asyncio.create_task(
        run_target_bash({
            "workspace": str(tmp_path),
            "command": cmd,
            "command_environment": command_environment,
            "timeout_seconds": 20,
        })
    )
    try:
        child_pid = int(
            await _wait_for_file(pid_file, timeout=10.0, abort_if=runner_task.done)
        )
        child_handle = _WindowsProcessHandle.open(child_pid)
        assert child_handle.wait_exited(0) is False
        go_file.write_text("go", encoding="utf-8")
        res = await asyncio.wait_for(runner_task, timeout=10.0)
        out = _as_dict(res.get("output"))
        assert res["outcome"] == "failed"
        assert _as_dict(res["failure"])["code"] == "command_failed"
        assert "The command was stopped: its output passed 64 MiB." in out["stderr"]
        assert "sibling-err" in out["stderr"]
        assert out["was_truncated"] is True
        assert child_handle.wait_exited(500) is True
    finally:
        with suppress(OSError):
            stop_marker.write_text("stop", encoding="utf-8")
        await _cleanup_task(runner_task)
        if child_handle is not None:
            with suppress(OSError):
                child_handle.terminate_and_close()


class _RecordedPartialResults:
    """A partial results publisher that keeps each result so far it is given."""

    def __init__(self) -> None:
        self.results: list[dict[str, Any]] = []

    async def publish(self, partial: ProvidedToolInvocationSucceeded) -> None:
        self.results.append(_as_dict(partial.structured_content))

    async def close(self, *, send_unsent: bool) -> None:
        return None


async def _until(condition: Callable[[], bool], *, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX live output test")
async def test_posix_call_with_a_reporter_shows_its_output_while_it_runs(
    tmp_path: Path,
) -> None:
    """*Prepare*: A call whose partial results target is a reporter, and a command
    that prints a line, waits for a file, then prints to stderr and to stdout
    a character split across two writes a second apart.
    *Do*: Run it, and create the file once the first line was shown.
    *Assert*: The first line shows while the command waits, then both streams
    with the split character held back until whole, then, as the command
    ended, all it printed; nothing shows once the call returned, and the
    result carries the whole output.
    """
    # Prepare
    gate = tmp_path / "go"
    published = _RecordedPartialResults()
    printer = _py(
        "import os, sys, time\n"
        "os.write(1, b'first\\n')\n"
        "while not os.path.exists(sys.argv[1]):\n"
        "    time.sleep(0.01)\n"
        "os.write(2, b'warn\\n')\n"
        "os.write(1, b'ol\\xc3')\n"
        "time.sleep(1)\n"
        "os.write(1, b'\\xa9\\n')\n"
    )
    command = f"{printer} {shlex.quote(str(gate))}"

    # Do
    with show_partial_results_at(ActionResultReporter(published)):
        run = asyncio.create_task(
            run_target_bash({"workspace": str(tmp_path), "command": command})
        )
    await _until(lambda: bool(published.results))
    shown_while_waiting = list(published.results)
    gate.touch()
    res = await asyncio.wait_for(run, timeout=10.0)
    shown_at_result = len(published.results)
    await asyncio.sleep(4 * FRAME_INTERVAL_SECONDS)

    # Assert
    assert shown_while_waiting == [
        {"command": command, "stdout": "first\n", "stderr": ""}
    ]
    assert {"command": command, "stdout": "first\nol", "stderr": "warn\n"} in (
        published.results
    )
    assert published.results[-1] == {
        "command": command,
        "stdout": "first\nolé\n",
        "stderr": "warn\n",
    }
    assert len(published.results) == shown_at_result
    out = _as_dict(res.get("output"))
    assert (out["stdout"], out["stderr"]) == ("first\nolé\n", "warn\n")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX live output test")
async def test_posix_call_shows_each_stream_up_to_the_live_output_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A live output limit of 4 bytes, a call whose partial results
    target is a reporter, and a command that prints 8 bytes, then waits.
    *Do*: Run it.
    *Assert*: The command and the output shown stop at 4 characters and 4
    bytes; the result carries all 8 bytes.
    """
    # Prepare
    monkeypatch.setattr(_target_bash_runner, "_LIVE_OUTPUT_MAX_BYTES", 4)
    published = _RecordedPartialResults()
    command = _py(
        "import os, time\nos.write(1, b'abc\\xc3\\xa9fgh')\ntime.sleep(0.5)\n"
    )

    # Do
    with show_partial_results_at(ActionResultReporter(published)):
        res = await run_target_bash({"workspace": str(tmp_path), "command": command})

    # Assert
    assert published.results == [
        {"command": command[:4], "stdout": "abc", "stderr": ""}
    ]
    assert _as_dict(res.get("output"))["stdout"] == "abcéfgh"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX live output test")
async def test_posix_call_that_ends_within_one_interval_shows_only_its_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A publication interval of 30 seconds, and a call whose
    partial results target is a reporter.
    *Do*: Run a command that prints a line and ends at once.
    *Assert*: Nothing shows, not even once it ended; the result carries the line.
    """
    # Prepare
    monkeypatch.setattr(_target_bash_runner, "FRAME_INTERVAL_SECONDS", 30)
    published = _RecordedPartialResults()

    # Do
    with show_partial_results_at(ActionResultReporter(published)):
        res = await run_target_bash({"workspace": str(tmp_path), "command": "echo hi"})

    # Assert
    assert published.results == []
    assert _as_dict(res.get("output"))["stdout"] == "hi\n"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX live output test")
async def test_a_call_whose_run_fails_shows_no_output_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A call whose partial results target is a reporter, and a run
    that prints a line, waits for it to show, prints another, then fails.
    *Do*: Run the call.
    *Assert*: The failure propagates, and only the first line was shown.
    """
    # Prepare
    published = _RecordedPartialResults()

    async def _failing_run(
        *, on_output: Callable[[str, bytes], None] | None, **_: object
    ) -> object:
        assert on_output is not None
        on_output("stdout", b"one\n")
        await _until(lambda: bool(published.results))
        on_output("stdout", b"two\n")
        raise RuntimeError("run failed")

    monkeypatch.setattr(_target_bash_runner, "_run_posix", _failing_run)

    # Do
    with (
        show_partial_results_at(ActionResultReporter(published)),
        pytest.raises(RuntimeError, match="run failed"),
    ):
        await run_target_bash({"workspace": str(tmp_path), "command": "ls"})

    # Assert
    assert published.results == [{"command": "ls", "stdout": "one\n", "stderr": ""}]


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX live output test")
async def test_posix_call_cancelled_while_it_prints_shows_nothing_after(
    tmp_path: Path,
) -> None:
    """*Prepare*: A call whose partial results target is a reporter, and a command
    that prints a line every 0.05 seconds for 30 seconds.
    *Do*: Cancel the call once its output showed, then wait several
    publication intervals.
    *Assert*: The call raises the cancellation, nothing more shows, and no
    task it started is left running.
    """
    # Prepare
    published = _RecordedPartialResults()
    tasks_before = asyncio.all_tasks()
    with show_partial_results_at(ActionResultReporter(published)):
        run = asyncio.create_task(
            run_target_bash({
                "workspace": str(tmp_path),
                "command": "for i in $(seq 600); do echo tick; sleep 0.05; done",
            })
        )
    await _until(lambda: bool(published.results))

    # Do
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    shown_when_cancelled = len(published.results)
    await asyncio.sleep(4 * FRAME_INTERVAL_SECONDS)

    # Assert
    assert len(published.results) == shown_when_cancelled
    assert asyncio.all_tasks() - tasks_before == {asyncio.current_task()} - tasks_before


class _FirstPublicationBlocks(_RecordedPartialResults):
    """A publisher whose first publication waits for ``release``."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def publish(self, partial: ProvidedToolInvocationSucceeded) -> None:
        if not self.entered.is_set():
            self.entered.set()
            await self.release.wait()
        await super().publish(partial)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX live output test")
async def test_posix_call_that_ends_during_a_publication_shows_all_its_output(
    tmp_path: Path,
) -> None:
    """*Prepare*: A call whose reporter's first publication blocks, and a command
    that prints a line, then another once the first publication started, then
    ends with a byte that starts no whole character.
    *Do*: Run it, and let the first publication go on once the command ended.
    *Assert*: The first publication lands whole, then the last one holds all
    the command printed, the cut character as a replacement character.
    """
    # Prepare
    gate = tmp_path / "go"
    published = _FirstPublicationBlocks()
    printer = _py(
        "import os, sys, time\n"
        "os.write(1, b'one\\n')\n"
        "while not os.path.exists(sys.argv[1]):\n"
        "    time.sleep(0.01)\n"
        "os.write(1, b'two\\n\\xc3')\n"
    )
    command = f"{printer} {shlex.quote(str(gate))}"
    with show_partial_results_at(ActionResultReporter(published)):
        run = asyncio.create_task(
            run_target_bash({"workspace": str(tmp_path), "command": command})
        )
    await asyncio.wait_for(published.entered.wait(), timeout=5)

    # Do
    gate.touch()
    await asyncio.sleep(0.5)
    published.release.set()
    await asyncio.wait_for(run, timeout=10)

    # Assert
    assert published.results == [
        {"command": command, "stdout": "one\n", "stderr": ""},
        {"command": command, "stdout": "one\ntwo\n\ufffd", "stderr": ""},
    ]


class _FirstPublicationOutlivesCancellation(_FirstPublicationBlocks):
    """A publisher whose first publication waits for ``release`` even when
    cancelled meanwhile, then lands and raises the cancellation.
    """

    async def publish(self, partial: ProvidedToolInvocationSucceeded) -> None:
        cancelled = False
        if not self.entered.is_set():
            self.entered.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    cancelled = True
        await _RecordedPartialResults.publish(self, partial)
        if cancelled:
            raise asyncio.CancelledError


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX live output test")
async def test_posix_call_cancelled_while_it_closes_its_output_leaves_no_task(
    tmp_path: Path,
) -> None:
    """*Prepare*: A call whose reporter's first publication outlives a
    cancellation, and a command that prints a line, then ends once that
    publication started.
    *Do*: Cancel the call while it waits for that publication to show the
    rest, and let the publication end a little later.
    *Assert*: The call raises the cancellation only once the publication
    ended: no task it started is left running.
    """
    # Prepare
    gate = tmp_path / "go"
    published = _FirstPublicationOutlivesCancellation()
    printer = _py(
        "import os, sys, time\n"
        "os.write(1, b'one\\n')\n"
        "while not os.path.exists(sys.argv[1]):\n"
        "    time.sleep(0.01)\n"
    )
    command = f"{printer} {shlex.quote(str(gate))}"
    tasks_before = asyncio.all_tasks()
    with show_partial_results_at(ActionResultReporter(published)):
        run = asyncio.create_task(
            run_target_bash({"workspace": str(tmp_path), "command": command})
        )
    await asyncio.wait_for(published.entered.wait(), timeout=5)
    gate.touch()
    await asyncio.sleep(0.5)

    # Do
    run.cancel()
    asyncio.get_running_loop().call_later(0.3, published.release.set)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, timeout=10)

    # Assert
    assert published.release.is_set()
    assert asyncio.all_tasks() - tasks_before == {asyncio.current_task()} - tasks_before


def test_a_call_without_a_reporter_has_no_live_output() -> None:
    """*Prepare*: No partial results target, then a target another host set.
    *Do*: Open the live output of a command under each.
    *Assert*: There is none: the command runs as it did before.
    """
    # Do
    no_target = _target_bash_runner._LiveOutput.open("ls")
    with show_partial_results_at(object()):
        another_hosts_target = _target_bash_runner._LiveOutput.open("ls")

    # Assert
    assert (no_target, another_hosts_target) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [False, True])
async def test_run_target_bash_explicit_env_and_shell_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    base = {"workspace": str(tmp_path), "command": "x"}
    if windows:
        seen: list[object] = []
        proc = _FakeManagedProcess(exit_code=0)
        _patch_fake_windows_runner(monkeypatch, proc, captured_env=seen)
        env = MappingProxyType({"Path": "C:\\Bin", "K": "1"})
        req = {**base, "command_environment": "powershell"}
        res = await run_target_bash(req, env=env)
        assert res["outcome"] == "succeeded" and type(seen[0]) is dict
        assert seen[0] is seen[1] and seen[0] == {"Path": "C:\\Bin", "K": "1"}
        return
    if os.name == "nt":
        pytest.skip("POSIX shell lookup")
    monkeypatch.setenv("VIBE_AMBIENT_ONLY", "server")
    monkeypatch.delenv("MISTRALAI_SANDBOX_COMMAND_SHELL", raising=False)
    monkeypatch.setattr(sandbox_helpers.shell, "_login_shell", lambda: None)
    body = '#!/bin/sh\nprintf "ok|%s|%s" "$C" "${VIBE_AMBIENT_ONLY:-u}"\n'
    (shim := tmp_path / "bash").write_text(body)
    shim.chmod(0o755)
    env = MappingProxyType({"PATH": str(tmp_path), "C": "tok"})
    res = await run_target_bash(base, env=env)
    assert res["outcome"] == "succeeded"
    assert _as_dict(res.get("output"))["stdout"] == "ok|tok|u"
