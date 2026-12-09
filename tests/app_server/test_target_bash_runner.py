"""Focused runner tests for the private async target foreground ``bash`` runner."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import os
from pathlib import Path
import select
import shlex
import signal
import sys
import time
from typing import Any, BinaryIO, Literal, cast

from mistralai.vibe.harness import sandbox_helpers
from mistralai.vibe.harness.sandbox_helpers import MAX_BASH_OUTPUT_BYTES
from mistralai.vibe.harness.sandbox_helpers.shell import (
    windows_bash_path,
    windows_powershell_path,
)
import pytest

from tests.core.utils.test_windows_job_process import _WindowsProcessHandle
from vibe.app_server import _target_bash_runner
from vibe.app_server._target_bash_runner import run_target_bash
from vibe.core.utils._posix_process_group import PosixProcessGroup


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
        monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", fail_thread)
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
    monkeypatch.setattr(_target_bash_runner, "is_windows", lambda: False)
    spawn_started, allow_spawn = asyncio.Event(), asyncio.Event()
    current = _FakeManagedProcess(allow_stop=True)
    inner_spawn: asyncio.Task[object] | None = None

    async def start_controlled(
        _s: str | list[str], *, cwd: Path, stdout: BinaryIO, stderr: BinaryIO
    ) -> _FakeManagedProcess:
        nonlocal inner_spawn
        del cwd, stdout, stderr
        inner_spawn = asyncio.current_task()
        spawn_started.set()
        await allow_spawn.wait()
        return current

    monkeypatch.setattr(_target_bash_runner, "_start_managed_process", start_controlled)
    t1 = asyncio.create_task(
        run_target_bash({"workspace": str(tmp_path), "command": "echo hi"})
    )
    await spawn_started.wait()
    t1.cancel()
    await asyncio.sleep(0)
    allow_spawn.set()
    with pytest.raises(asyncio.CancelledError):
        await t1
    assert current.stop_finished and current.closed and not current.released

    spawn_started.clear()
    allow_spawn.clear()
    t_inner = asyncio.create_task(
        run_target_bash({"workspace": str(tmp_path), "command": "echo hi"})
    )
    await spawn_started.wait()
    assert inner_spawn is not None
    inner_spawn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t_inner, timeout=1.0)

    allow_spawn.set()
    for cancel_inner_stop in (False, True):
        current = _FakeManagedProcess()
        task = asyncio.create_task(
            run_target_bash({"workspace": str(tmp_path), "command": "echo hi"})
        )
        await current.wait_started.wait()
        task.cancel()
        await current.stop_started.wait()
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done() and current.stop_task is not None
        if cancel_inner_stop:
            current.stop_task.cancel()
        else:
            current.allow_stop.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)
        assert (
            current.closed
            and not current.released
            and (cancel_inner_stop or current.stop_finished)
        )


@pytest.mark.asyncio
async def test_windows_delegation_for_timeout_ordinary_exit_and_missing_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_target_bash_runner, "is_windows", lambda: True)
    monkeypatch.setattr(
        _target_bash_runner, "windows_command_args", lambda c, s=None: [str(s), "-c", c]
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

    def missing_resolve(_c: str, _s: object = None) -> list[str]:
        raise FileNotFoundError("no shell executable")

    monkeypatch.setattr(_target_bash_runner, "windows_command_args", missing_resolve)
    res_resolve = await run_target_bash({"workspace": str(tmp_path), "command": "echo"})
    assert res_resolve["outcome"] == "failed"
    assert _as_dict(res_resolve["failure"])["code"] == "shell_not_found"
