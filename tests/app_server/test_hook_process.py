from __future__ import annotations

import asyncio
from collections.abc import Mapping
import contextlib
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import threading
import time
from typing import Any

import pytest

from tests.app_server._shared_servers import (
    IN_PROCESS_BUILD,
    EchoHost,
    connect_when_listening,
    hello_line,
    listening_setup,
    no_sessions,
    read_line,
    short_vibe_home,
)
from vibe.app_server import _hook_process
from vibe.app_server._hook_process import (
    HookCommandError,
    HookProcess,
    run_hook_command,
)
from vibe.app_server._shared_serving import SharedListenerServer
from vibe.utils import _posix_spawn

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX hook spawn path"),
    pytest.mark.timeout(60),
    pytest.mark.usefixtures("host_platform"),
]


def _base_env() -> Mapping[str, str]:
    return dict(os.environ)


def test_posix_hook_uses_posix_spawn_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    calls: list[tuple[int, str, list[str], dict[str, object]]] = []
    real_posix_spawn = os.posix_spawn

    def spy_posix_spawn(
        path: str, argv: list[str], env: Mapping[str, str], **kwargs: Any
    ) -> int:
        calls.append((threading.get_ident(), path, list(argv), dict(kwargs)))
        return real_posix_spawn(path, argv, env, **kwargs)

    async def fail_subprocess(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("asyncio.create_subprocess_* must not run on POSIX")

    monkeypatch.setattr(os, "posix_spawn", spy_posix_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", fail_subprocess)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_subprocess)

    async def scenario() -> tuple[int, str]:
        loop_thread = threading.get_ident()
        stdout = await run_hook_command(
            "cat",
            default_cwd=tmp_path,
            timeout_s=10.0,
            stdin=b'{"ok":true}',
            base_env=_base_env,
        )
        return loop_thread, stdout

    loop_thread, stdout = asyncio.run(scenario())

    assert stdout == '{"ok":true}'
    assert len(calls) == 1
    spawn_thread, path, argv, kwargs = calls[0]
    assert spawn_thread != loop_thread
    assert path == "/bin/sh"
    assert argv[-1] == "cat"
    assert kwargs["setsid"] is True
    assert kwargs["setsigmask"] == ()
    assert isinstance(kwargs["setsigdef"], list)


@pytest.mark.parametrize(
    "dirname", ["plain", "dir with spaces", "-leading-dash", "quote'and$var"]
)
def test_posix_hook_propagates_cwd_and_env(tmp_path: Path, dirname: str) -> None:
    work_dir = tmp_path / dirname
    work_dir.mkdir()

    async def scenario() -> str:
        return await run_hook_command(
            'pwd; printf "%s|%s|%s" "$HOOK_EXTRA" "$0" "$#"',
            default_cwd=tmp_path,
            timeout_s=10.0,
            stdin=b"",
            hook_process=HookProcess(cwd=work_dir, env={"HOOK_EXTRA": "val-42"}),
            base_env=_base_env,
        )

    output = asyncio.run(scenario())
    lines = output.splitlines()
    assert Path(lines[0]).resolve() == work_dir.resolve()
    assert lines[1] == "val-42|/bin/sh|0"


def test_posix_hook_preserves_symlink_cwd_and_dotdot(tmp_path: Path) -> None:
    real_parent = tmp_path / "real_parent"
    real_child = real_parent / "child"
    real_sibling = real_parent / "sibling"
    real_child.mkdir(parents=True)
    real_sibling.mkdir(parents=True)
    link = tmp_path / "link_to_child"
    link.symlink_to(real_child)

    async def scenario() -> tuple[str, str]:
        logical_pwd = await run_hook_command(
            'printf "%s" "$PWD"',
            default_cwd=link,
            timeout_s=10.0,
            stdin=b"",
            base_env=_base_env,
        )
        dotdot_pwd = await run_hook_command(
            "pwd -P",
            default_cwd=Path(f"{link}/../sibling"),
            timeout_s=10.0,
            stdin=b"",
            base_env=_base_env,
        )
        return logical_pwd, dotdot_pwd.strip()

    logical_pwd, dotdot_pwd = asyncio.run(scenario())
    assert logical_pwd == str(link)
    assert Path(dotdot_pwd).resolve() == real_sibling.resolve()


def test_posix_hook_rejects_missing_or_file_cwd(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("hi")

    async def run_in(target: Path) -> None:
        await run_hook_command(
            "true", default_cwd=target, timeout_s=5.0, stdin=b"", base_env=_base_env
        )

    with pytest.raises(HookCommandError, match="failed to start"):
        asyncio.run(run_in(missing))

    with pytest.raises(HookCommandError, match="failed to start"):
        asyncio.run(run_in(not_a_dir))


def test_posix_hook_base_env_oserror_raises_hook_command_error(tmp_path: Path) -> None:
    def failing_env() -> Mapping[str, str]:
        raise PermissionError("cannot read .env")

    async def scenario() -> None:
        await run_hook_command(
            "true", default_cwd=tmp_path, timeout_s=5.0, stdin=b"", base_env=failing_env
        )

    with pytest.raises(HookCommandError, match="failed to start"):
        asyncio.run(scenario())


def test_posix_hook_closes_inheritable_fds(tmp_path: Path) -> None:
    read_fd, write_fd = os.pipe()
    os.set_inheritable(read_fd, True)
    os.set_inheritable(write_fd, True)
    try:
        os.write(write_fd, b"secret-token")
        probe_script = (
            "import errno, os, sys\n"
            "leaked = []\n"
            f"for fd in ({read_fd}, {write_fd}):\n"
            "  try:\n"
            "    os.fstat(fd)\n"
            "    leaked.append(fd)\n"
            "  except OSError as e:\n"
            "    if e.errno != errno.EBADF: raise\n"
            "sys.stdout.write(','.join(map(str, leaked)) or 'NONE')\n"
        )

        async def check_fds() -> str:
            return await run_hook_command(
                f"{shlex.quote(sys.executable)} -c {shlex.quote(probe_script)}",
                default_cwd=tmp_path,
                timeout_s=10.0,
                stdin=b"",
                base_env=_base_env,
            )

        assert asyncio.run(check_fds()) == "NONE"
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_posix_hook_handles_large_stdin_early_exit_and_output_cap(
    tmp_path: Path,
) -> None:
    large_stdin = b"x" * 200_000

    async def scenario() -> tuple[str, str, str]:
        echoed = await run_hook_command(
            "wc -c",
            default_cwd=tmp_path,
            timeout_s=10.0,
            stdin=large_stdin,
            base_env=_base_env,
        )
        ignored = await run_hook_command(
            "printf done",
            default_cwd=tmp_path,
            timeout_s=10.0,
            stdin=large_stdin,
            base_env=_base_env,
        )
        capped = await run_hook_command(
            f"{shlex.quote(sys.executable)} -c "
            "\"import sys; sys.stdout.buffer.write(b'a' * 1200000)\"",
            default_cwd=tmp_path,
            timeout_s=10.0,
            stdin=b"",
            base_env=_base_env,
        )
        return echoed.strip(), ignored, capped

    echoed_count, ignored, capped = asyncio.run(scenario())
    assert int(echoed_count) == len(large_stdin)
    assert ignored == "done"
    assert len(capped) == _hook_process._MAX_HOOK_OUTPUT_BYTES


def test_posix_hook_large_stdin_with_background_child_does_not_deadlock(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "bg_large_stdin.pid"
    large_stdin = b"y" * 200_000

    async def scenario() -> str:
        return await run_hook_command(
            f"sleep 30 & printf '%s\\n' \"$!\" > {shlex.quote(str(pid_file))}; printf ok",
            default_cwd=tmp_path,
            timeout_s=5.0,
            stdin=large_stdin,
            base_env=_base_env,
        )

    assert asyncio.run(scenario()) == "ok"
    bg_pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(bg_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.02)
    assert not alive, f"background process {bg_pid} survived hook exit"


def test_posix_hook_high_throughput_stdout_does_not_starve_event_loop(
    tmp_path: Path,
) -> None:
    async def scenario() -> tuple[int, int]:
        ticks = 0
        stop = False

        async def heartbeat() -> None:
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.005)

        hb = asyncio.create_task(heartbeat())
        try:
            out = await run_hook_command(
                (
                    f"{shlex.quote(sys.executable)} -c "
                    '\'import sys, time; buf = b"a" * 65536\n'
                    "for _ in range(32):\n"
                    "  sys.stdout.buffer.write(buf); sys.stdout.buffer.flush()\n"
                    "  time.sleep(0.002)'"
                ),
                default_cwd=tmp_path,
                timeout_s=10.0,
                stdin=b"",
                base_env=_base_env,
            )
        finally:
            stop = True
            await hb
        return len(out), ticks

    out_len, ticks = asyncio.run(scenario())
    assert out_len == _hook_process._MAX_HOOK_OUTPUT_BYTES
    assert ticks >= 5


def test_posix_hook_kills_process_group_on_timeout_and_on_exit(tmp_path: Path) -> None:
    pid_file_timeout = tmp_path / "bg_timeout.pid"
    pid_file_exit = tmp_path / "bg_exit.pid"
    q_timeout = shlex.quote(str(pid_file_timeout))
    q_exit = shlex.quote(str(pid_file_exit))

    async def scenario() -> None:
        with pytest.raises(HookCommandError, match="timed out"):
            await run_hook_command(
                f'sleep 30 & printf "%s\\n" "$!" > {q_timeout}; sleep 30',
                default_cwd=tmp_path,
                timeout_s=2.0,
                stdin=b"",
                base_env=_base_env,
            )
        out = await run_hook_command(
            f'sleep 30 & printf "%s\\n" "$!" > {q_exit}; printf ok',
            default_cwd=tmp_path,
            timeout_s=5.0,
            stdin=b"",
            base_env=_base_env,
        )
        assert out == "ok"

    asyncio.run(scenario())

    for pid_file in (pid_file_timeout, pid_file_exit):
        bg_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(bg_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.02)
        assert not alive, f"background process {bg_pid} survived hook exit"


def test_posix_hook_cancellation_during_spawn_cleans_up_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    spawn_started = threading.Event()
    allow_spawn = threading.Event()
    spawned_pids: list[int] = []
    real_posix_spawn = os.posix_spawn

    def slow_posix_spawn(
        path: str, argv: list[str], env: Mapping[str, str], **kwargs: Any
    ) -> int:
        spawn_started.set()
        allow_spawn.wait(timeout=5.0)
        pid = real_posix_spawn(path, argv, env, **kwargs)
        spawned_pids.append(pid)
        return pid

    monkeypatch.setattr(os, "posix_spawn", slow_posix_spawn)

    async def scenario() -> None:
        task = asyncio.create_task(
            run_hook_command(
                "sleep 30",
                default_cwd=tmp_path,
                timeout_s=10.0,
                stdin=b"",
                base_env=_base_env,
            )
        )
        await asyncio.to_thread(spawn_started.wait, 5.0)
        task.cancel()
        await asyncio.sleep(0.02)
        allow_spawn.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    deadline = time.monotonic() + 2.0
    while not spawned_pids and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(spawned_pids) == 1
    pid = spawned_pids[0]
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.01)
    assert not alive


def test_posix_hook_falls_back_when_posix_spawn_raises_not_implemented(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from vibe.utils import _posix_spawn as posix_spawn

    assert sys.platform != "win32"

    def refuse_posix_spawn(*_args: object, **_kwargs: object) -> int:
        raise NotImplementedError("posix_spawn unsupported")

    monkeypatch.setattr(os, "posix_spawn", refuse_posix_spawn)
    posix_spawn.reset_posix_spawn_refused()

    async def scenario() -> list[str]:
        return [
            await run_hook_command(
                "printf fallback-ok",
                default_cwd=tmp_path,
                timeout_s=10.0,
                stdin=b"",
                base_env=_base_env,
            )
            for _ in range(2)
        ]

    try:
        with caplog.at_level(logging.WARNING, logger=posix_spawn.logger.name):
            assert asyncio.run(scenario()) == ["fallback-ok", "fallback-ok"]
        assert posix_spawn.posix_spawn_refused() is True
        warnings = [
            record
            for record in caplog.records
            if "os.posix_spawn refused" in record.getMessage()
        ]
        assert len(warnings) == 1
    finally:
        posix_spawn.reset_posix_spawn_refused()


def test_posix_hook_reports_a_clean_error_when_the_spawn_executor_is_saturated(
    tmp_path: Path,
) -> None:
    """A saturated ``spawn`` executor raises ``PosixSpawnBackpressureError``, which
    is a ``RuntimeError``, not an ``OSError``. The hook path must turn it into a
    ``HookCommandError`` like every other start failure, not let it escape
    uncaught.
    """
    from vibe.utils import _posix_spawn as posix_spawn

    assert sys.platform != "win32"

    posix_spawn.reset_executors()
    try:
        posix_spawn.configure_executors(spawn_workers=1, spawn_max_queue=0)

        async def scenario() -> str:
            return await run_hook_command(
                "cat",
                default_cwd=tmp_path,
                timeout_s=10.0,
                stdin=b"",
                base_env=_base_env,
            )

        with pytest.raises(HookCommandError, match="saturated"):
            asyncio.run(scenario())
    finally:
        posix_spawn.reset_executors()


def test_posix_hook_unwraps_a_task_group_exception_group_around_backpressure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run_posix_shell_command`` runs its reader, writer, and exit-wait tasks in
    an ``asyncio.TaskGroup``. A ``PosixSpawnBackpressureError`` raised by one of
    those tasks (the reap executor refusing a late submission) reaches the hook
    as an ``ExceptionGroup``, not the bare error. The hook path must still turn
    it into a ``HookCommandError``, not let the group escape uncaught.
    """
    from vibe.utils._posix_spawn import PosixSpawnBackpressureError

    async def refuse(*_args: object, **_kwargs: object) -> object:
        raise ExceptionGroup(
            "hook spawn failed", [PosixSpawnBackpressureError("reap", 1, 1)]
        )

    monkeypatch.setattr(_hook_process, "run_posix_shell_command", refuse)

    async def scenario() -> str:
        return await run_hook_command(
            "true", default_cwd=tmp_path, timeout_s=5.0, stdin=b"", base_env=_base_env
        )

    with pytest.raises(HookCommandError, match="saturated"):
        asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failures", "expected_reason"),
    [
        pytest.param(
            [OSError("boom"), TimeoutError()], "timed out", id="timeout-over-start"
        ),
        pytest.param(
            [OSError("boom"), _posix_spawn.PosixSpawnBackpressureError("reap", 1, 1)],
            "spawn executor is saturated: posix_reap executor queue is full "
            "(1 >= 1); shedding load instead of queuing unbounded work",
            id="backpressure-over-start",
        ),
        pytest.param(
            [_posix_spawn.PosixSpawnBackpressureError("reap", 1, 1), TimeoutError()],
            "timed out",
            id="timeout-over-backpressure",
        ),
    ],
)
def test_posix_hook_raises_one_clean_error_when_a_group_has_multiple_known_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: list[Exception],
    expected_reason: str,
) -> None:
    """*Prepare*: A task group with leaves matching multiple hook error handlers.
    *Do*: Run the hook.
    *Assert*: Raise one ``HookCommandError`` using handler priority, not leaf order.
    """

    async def grouped_failure(*_args: object, **_kwargs: object) -> object:
        raise ExceptionGroup("hook spawn failed", failures)

    monkeypatch.setattr(_hook_process, "run_posix_shell_command", grouped_failure)

    async def scenario() -> str:
        return await run_hook_command(
            "true", default_cwd=tmp_path, timeout_s=5.0, stdin=b"", base_env=_base_env
        )

    with pytest.raises(HookCommandError) as caught:
        asyncio.run(scenario())
    assert caught.value.reason == expected_reason


def test_posix_hook_raises_one_clean_error_when_a_group_has_an_unmatched_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A nested task group with a timeout and an unrelated ValueError.
    *Do*: Run the hook.
    *Assert*: Raise only ``HookCommandError("timed out")``.
    """

    async def mixed_failure(*_args: object, **_kwargs: object) -> object:
        raise ExceptionGroup(
            "hook spawn failed",
            [ExceptionGroup("reader failed", [TimeoutError()]), ValueError("bad")],
        )

    monkeypatch.setattr(_hook_process, "run_posix_shell_command", mixed_failure)

    async def scenario() -> str:
        return await run_hook_command(
            "true", default_cwd=tmp_path, timeout_s=5.0, stdin=b"", base_env=_base_env
        )

    with pytest.raises(HookCommandError) as caught:
        asyncio.run(scenario())
    assert caught.value.reason == "timed out"


def test_posix_hook_preserves_cancellation_in_a_mixed_base_exception_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A base exception group containing cancellation and an OS error.
    *Do*: Run the hook.
    *Assert*: Propagate the original group unchanged.
    """
    cancellation: BaseExceptionGroup[BaseException] = BaseExceptionGroup(
        "hook spawn cancelled", [asyncio.CancelledError(), OSError("boom")]
    )

    async def cancelled(*_args: object, **_kwargs: object) -> object:
        raise cancellation

    monkeypatch.setattr(_hook_process, "run_posix_shell_command", cancelled)

    async def scenario() -> str:
        return await run_hook_command(
            "true", default_cwd=tmp_path, timeout_s=5.0, stdin=b"", base_env=_base_env
        )

    with pytest.raises(BaseExceptionGroup) as caught:
        asyncio.run(scenario())
    assert caught.value is cancellation


def test_posix_hook_timeout_honored_under_starved_default_executor_and_fallback_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import concurrent.futures

    from vibe.utils import _posix_spawn as posix_spawn

    assert sys.platform != "win32"
    monkeypatch.setattr(
        posix_spawn, "open_posix_exit_descriptor", lambda *_a, **_kw: None
    )

    async def scenario() -> float:
        loop = asyncio.get_running_loop()
        starved = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        loop.set_default_executor(starved)
        release = threading.Event()
        entered = threading.Barrier(3)

        def block_default() -> None:
            entered.wait(timeout=3.0)
            release.wait(timeout=5.0)

        futs = [loop.run_in_executor(None, block_default) for _ in range(2)]
        entered.wait(timeout=3.0)
        try:
            t0 = time.monotonic()
            with pytest.raises(HookCommandError, match="timed out"):
                await run_hook_command(
                    "sleep 10",
                    default_cwd=tmp_path,
                    timeout_s=0.2,
                    stdin=b"",
                    base_env=_base_env,
                )
            return time.monotonic() - t0
        finally:
            release.set()
            await asyncio.gather(*futs, return_exceptions=True)
            starved.shutdown(wait=False)

    assert asyncio.run(scenario()) < 1.0


def test_posix_hook_35_concurrent_load_bounds_loop_lag_and_enforces_timeouts(
    tmp_path: Path,
) -> None:
    import concurrent.futures

    assert sys.platform != "win32"

    async def scenario() -> tuple[float, int, int]:
        loop = asyncio.get_running_loop()
        starved = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        loop.set_default_executor(starved)
        release = threading.Event()
        entered = threading.Barrier(5)

        def saturate_default() -> None:
            entered.wait(timeout=3.0)
            release.wait(timeout=10.0)

        futs = [loop.run_in_executor(None, saturate_default) for _ in range(4)]
        entered.wait(timeout=3.0)

        lags: list[float] = []
        stop_probe = False

        async def measure_lag() -> None:
            interval = 0.01
            expected = time.monotonic() + interval
            while not stop_probe:
                await asyncio.sleep(interval)
                now = time.monotonic()
                lags.append(max(0.0, now - expected))
                expected = now + interval

        async def run_one(index: int) -> str:
            if index % 7 == 0:
                with pytest.raises(HookCommandError, match="timed out"):
                    await run_hook_command(
                        "sleep 5",
                        default_cwd=tmp_path,
                        timeout_s=0.2,
                        stdin=b"",
                        base_env=_base_env,
                    )
                return "timed_out"
            out = await run_hook_command(
                f"printf ok-{index}",
                default_cwd=tmp_path,
                timeout_s=5.0,
                stdin=b"",
                base_env=_base_env,
            )
            assert out == f"ok-{index}"
            return "ok"

        probe = asyncio.create_task(measure_lag())
        try:
            results = await asyncio.gather(*(run_one(i) for i in range(35)))
        finally:
            stop_probe = True
            await probe
            release.set()
            await asyncio.gather(*futs, return_exceptions=True)
            starved.shutdown(wait=False)

        return (max(lags, default=0.0), results.count("ok"), results.count("timed_out"))

    max_lag, ok_count, timeout_count = asyncio.run(scenario())
    assert ok_count == 30
    assert timeout_count == 5
    assert max_lag < 0.25


def test_shared_server_hello_stays_responsive_during_concurrent_hook_spawns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    real_posix_spawn = os.posix_spawn
    spawns_entered = threading.Event()
    release_spawns = threading.Event()

    def slow_kernel_spawn(
        path: str, argv: list[str], env: Mapping[str, str], **kwargs: Any
    ) -> int:
        spawns_entered.set()
        release_spawns.wait(timeout=5.0)
        time.sleep(0.04)
        return real_posix_spawn(path, argv, env, **kwargs)

    monkeypatch.setattr(os, "posix_spawn", slow_kernel_spawn)

    def probe_status(sock_path: Path) -> float:
        t0 = time.monotonic()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2.0)
            client.connect(os.fspath(sock_path))
            client.sendall(hello_line(IN_PROCESS_BUILD, "status"))
            answer = read_line(client)
        assert answer is not None and answer["ok"] is True
        return time.monotonic() - t0

    async def scenario() -> tuple[list[str], list[float]]:
        with (
            short_vibe_home() as vibe_home,
            listening_setup(vibe_home, IN_PROCESS_BUILD) as setup,
        ):
            listener = SharedListenerServer(
                EchoHost(), setup, self_check_interval_s=60.0, sessions=no_sessions
            )
            server_task = asyncio.create_task(listener.serve())
            with await asyncio.to_thread(
                connect_when_listening, setup.endpoint.socket, timeout_s=5.0
            ):
                pass
            latencies: list[float] = []
            probe_errors: list[BaseException] = []

            def probe_during_spawns() -> None:
                try:
                    assert spawns_entered.wait(timeout=5.0)
                    for _ in range(5):
                        latencies.append(probe_status(setup.endpoint.socket))
                        time.sleep(0.01)
                except BaseException as exc:
                    probe_errors.append(exc)
                finally:
                    release_spawns.set()

            probe_thread = threading.Thread(target=probe_during_spawns, daemon=True)
            probe_thread.start()
            try:
                outputs = list(
                    await asyncio.gather(
                        *(
                            run_hook_command(
                                f"printf hook-{idx}",
                                default_cwd=tmp_path,
                                timeout_s=10.0,
                                stdin=json.dumps({"i": idx}).encode(),
                                base_env=_base_env,
                            )
                            for idx in range(16)
                        )
                    )
                )
            finally:
                release_spawns.set()
                await asyncio.to_thread(probe_thread.join, 5.0)
                listener.stop()
                with contextlib.suppress(asyncio.CancelledError):
                    await server_task
            assert not probe_errors, f"probe failed: {probe_errors!r}"
            return outputs, latencies

    outputs, latencies = asyncio.run(scenario())
    assert outputs == [f"hook-{idx}" for idx in range(16)]
    assert len(latencies) == 5
    assert max(latencies) < 0.5, f"hello stalled under hook burst: {latencies}"
