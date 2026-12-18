"""Edge-case, error-recovery, and concurrency tests for POSIX process groups."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import errno
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

from tests.app_server.process.test_posix_process_group import (
    _assert_reaped_after_last_signal,
    _caller_pipe,
    _ChildExitProbe,
    _install_fake_waitid,
    _py,
    _record_lifecycle,
    _sigterm_ignoring_child_code,
    _spawn_stdin_gated_group,
    _spy_monitor_lifecycle,
    _wait_for_file,
    _wait_for_zombie,
)
from vibe.app_server._process import _posix_process_group
from vibe.app_server._process._posix_exit_descriptor import PosixExitDescriptor
from vibe.app_server._process._posix_process_group import (
    PosixProcessGroup,
    spawn_posix_process_group,
)

pytestmark = pytest.mark.usefixtures("host_platform")


def _record_poll_reaps(
    monkeypatch: pytest.MonkeyPatch,
    managed: PosixProcessGroup,
    timeline: list[tuple[str, int, int, bool]],
) -> None:
    """Record Popen.poll() reaps missed by os.waitpid monkeypatching."""
    prev_poll = subprocess.Popen.poll

    def spy_poll(proc: subprocess.Popen[Any]) -> int | None:
        was_unreaped = proc.pid == managed.pid and proc.returncode is None
        before = len(timeline)
        rc = prev_poll(proc)
        if (
            was_unreaped
            and rc is not None
            and not any(event[0] == "reap" for event in timeline[before:])
        ):
            timeline.append(("reap", managed.pid, os.WNOHANG, True))
        return rc

    monkeypatch.setattr(subprocess.Popen, "poll", spy_poll)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX pre-exited zombie test")
async def test_observes_already_exited_unreaped_leader_without_reaping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    for force_esrch in (False, True):
        proc = subprocess.Popen(
            ["/bin/sh", "-c", "exit 0"],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        assert proc.stdout is not None
        try:
            assert proc.stdout.read() == b""
            await _wait_for_zombie(proc.pid)
            if force_esrch:

                def raise_esrch(_pid: int, **_kw: object) -> PosixExitDescriptor | None:
                    raise ProcessLookupError(errno.ESRCH, "No such process")

                monkeypatch.setattr(os, "waitid", None, raising=False)
                monkeypatch.setattr(
                    _posix_process_group, "open_posix_exit_descriptor", raise_esrch
                )
            managed = PosixProcessGroup(proc, asyncio.get_running_loop())
            try:
                await asyncio.wait_for(managed.wait(), timeout=0.5)
                assert not managed.is_reaped and proc.returncode is None
                assert managed.release_on_exit()
                assert managed.is_reaped and managed.returncode == 0
            finally:
                managed.close()
        finally:
            with suppress(OSError):
                proc.stdout.close()
            if proc.returncode is None:
                proc.kill()
                proc.wait(timeout=2.0)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX fallback close wakeup test")
async def test_stops_waitid_polling_and_wakes_waiter_when_closed_on_fallback_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    polls: list[int] = []
    monkeypatch.setattr(
        _posix_process_group, "open_posix_exit_descriptor", lambda _pid, **_kw: None
    )
    monkeypatch.setattr(_posix_process_group, "_POLL_INTERVAL_SECONDS", 60.0)
    _install_fake_waitid(
        monkeypatch, lambda _idtype, pid, _options: (polls.append(pid), None)[1]
    )
    async with _spawn_stdin_gated_group(tmp_path) as (managed, _release_stdin):
        wait_task = asyncio.create_task(managed.wait())
        await asyncio.sleep(0)
        count_before_close = len(polls)
        assert count_before_close >= 1

        assert not managed.close()
        with pytest.raises(RuntimeError, match="closed before leader exited"):
            await asyncio.wait_for(wait_task, timeout=0.5)
        assert len(polls) == count_before_close

        with pytest.raises(RuntimeError, match="closed before leader exited"):
            await asyncio.wait_for(managed.wait(), timeout=0.5)
        assert len(polls) == count_before_close


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership loss test")
async def test_surfaces_ownership_loss_and_cleans_up_reader_on_probe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    loop = asyncio.get_running_loop()

    proc = subprocess.Popen(["/bin/sh", "-c", "exit 0"], cwd=tmp_path)
    assert proc.wait(timeout=2.0) == 0

    def raise_esrch(_pid: int, **_kw: object) -> PosixExitDescriptor | None:
        raise ProcessLookupError(errno.ESRCH, "gone")

    monkeypatch.setattr(_posix_process_group, "open_posix_exit_descriptor", raise_esrch)
    monkeypatch.setattr(os, "waitid", None, raising=False)
    with pytest.raises(ProcessLookupError):
        PosixProcessGroup(proc, loop)

    def raise_echild(_idtype: int, _pid: int, _options: int) -> object:
        raise ChildProcessError(errno.ECHILD, "No child processes")

    _install_fake_waitid(monkeypatch, raise_echild)
    with pytest.raises(ChildProcessError):
        PosixProcessGroup(proc, loop)

    added: list[int] = []
    removed: list[int] = []
    closed: list[int] = []
    monkeypatch.setattr(
        _posix_process_group,
        "open_posix_exit_descriptor",
        lambda _pid, **_kw: PosixExitDescriptor(
            fd=99124, close=lambda: closed.append(99124)
        ),
    )
    monkeypatch.setattr(loop, "add_reader", lambda fd, _cb, *_a: added.append(fd))
    monkeypatch.setattr(loop, "remove_reader", lambda fd: (removed.append(fd), True)[1])
    with pytest.raises(ChildProcessError):
        PosixProcessGroup(proc, loop)
    assert added == [99124] and removed == [99124] and closed == [99124]


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX watcher abort cleanup test")
async def test_watcher_setup_failure_aborts_unwatched_child_without_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    real_popen, real_waitpid = subprocess.Popen, os.waitpid
    spawned: list[subprocess.Popen[Any]] = []

    def spy_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    def fail_add_reader(fd: int, *_args: object) -> None:
        raise RuntimeError(f"add_reader failed for {fd}")

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    monkeypatch.setattr(os, "waitid", None, raising=False)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_reader", fail_add_reader)

    with _caller_pipe() as (read_fd, write_fd, close_write):
        with pytest.raises(RuntimeError, match="cannot monitor POSIX process exit"):
            await spawn_posix_process_group(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=tmp_path,
                stdout=write_fd,
            )

        assert len(spawned) == 1
        proc = spawned[0]
        assert proc.returncode is not None
        assert proc.stdout is None
        close_write()
        assert os.read(read_fd, 16) == b""
        with pytest.raises(ChildProcessError):
            real_waitpid(proc.pid, os.WNOHANG)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX watcher error non-blocking test")
async def test_watcher_error_does_not_call_blocking_wait_or_leak_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    loop = asyncio.get_running_loop()
    real_waitpid = os.waitpid
    blocking_wait_calls: list[int] = []
    callbacks: list[Callable[[], None]] = []
    closed: list[bool] = []

    def fail_read() -> bool:
        raise OSError("simulated watcher failure")

    def forbid_blocking_wait(self: subprocess.Popen[Any], *_a: Any, **_kw: Any) -> int:
        blocking_wait_calls.append(self.pid)
        raise AssertionError("blocking Popen.wait must not run after watcher error")

    monkeypatch.setattr(os, "waitid", None, raising=False)
    monkeypatch.setattr(
        _posix_process_group,
        "open_posix_exit_descriptor",
        lambda _pid, **_kw: PosixExitDescriptor(
            fd=99200, close=lambda: closed.append(True), read_ready=fail_read
        ),
    )
    monkeypatch.setattr(loop, "add_reader", lambda _fd, cb, *_a: callbacks.append(cb))
    monkeypatch.setattr(loop, "remove_reader", lambda _fd: True)
    monkeypatch.setattr(subprocess.Popen, "wait", forbid_blocking_wait)

    managed = await spawn_posix_process_group(
        ["/bin/sh", "-c", "sleep 30"], cwd=tmp_path
    )
    try:
        wait_task = asyncio.create_task(managed.wait())
        await asyncio.sleep(0)
        callbacks[0]()
        with pytest.raises(OSError, match="simulated watcher failure"):
            await asyncio.wait_for(wait_task, timeout=1.0)
        assert closed == [True]
        assert await managed.terminate(timeout_seconds=1.0, term_grace_seconds=0.1)
        assert blocking_wait_calls == []
        with pytest.raises(ChildProcessError):
            real_waitpid(managed.pid, os.WNOHANG)
    finally:
        managed.close()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX mid-wait fallback deadline test")
async def test_mid_wait_descriptor_error_falls_back_to_waitid_preserving_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    loop = asyncio.get_running_loop()
    callbacks: list[Callable[[], None]] = []
    closed: list[bool] = []
    clock = [100.0]
    polls: list[int] = []

    def fail_read() -> bool:
        raise OSError("simulated mid-wait error")

    monkeypatch.setattr(
        _posix_process_group,
        "open_posix_exit_descriptor",
        lambda _pid, **_kw: PosixExitDescriptor(
            fd=99202, close=lambda: closed.append(True), read_ready=fail_read
        ),
    )
    monkeypatch.setattr(loop, "add_reader", lambda _fd, cb, *_a: callbacks.append(cb))
    monkeypatch.setattr(loop, "remove_reader", lambda _fd: True)
    monkeypatch.setattr(
        _posix_process_group, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    _install_fake_waitid(
        monkeypatch, lambda _idtype, pid, _options: (polls.append(pid), None)[1]
    )

    managed = await spawn_posix_process_group(
        ["/bin/sh", "-c", "sleep 30"], cwd=tmp_path
    )
    try:
        wait_task = asyncio.create_task(
            managed._wait_for_leader_exit(timeout_seconds=0.2)
        )
        await asyncio.sleep(0)
        clock[0] = 100.25
        callbacks[0]()
        assert await asyncio.wait_for(wait_task, timeout=1.0) is False
        assert closed == [True] and len(polls) <= 4
    finally:
        monkeypatch.setattr(_posix_process_group, "time", time)
        await managed.terminate(timeout_seconds=1.0, term_grace_seconds=0.1, force=True)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX terminate after close test")
@pytest.mark.parametrize("simulate_linux_delay", [False, True])
async def test_allows_terminate_after_close_without_reopening_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulate_linux_delay: bool
) -> None:
    assert sys.platform != "win32"
    loop = asyncio.get_running_loop()
    opened_fds, _, _, _ = _spy_monitor_lifecycle(monkeypatch, loop)
    real_killpg = os.killpg
    if simulate_linux_delay:
        monkeypatch.setattr(sys, "platform", "linux")
    async with _spawn_stdin_gated_group(tmp_path) as (managed, _release_stdin):
        assert not managed.close()
        assert not managed.is_reaped
        if simulate_linux_delay:
            scheduled = False

            def delayed_killpg(pgid: int, sig: int) -> None:
                nonlocal scheduled
                if sig == signal.SIGKILL:
                    if not scheduled:
                        scheduled = True
                        loop.call_later(
                            0.05, lambda: _killpg_suppress(real_killpg, pgid)
                        )
                    return
                if sig == signal.SIGTERM:
                    return
                real_killpg(pgid, sig)

            monkeypatch.setattr(os, "killpg", delayed_killpg)
        try:
            assert await managed.terminate(timeout_seconds=1.0, term_grace_seconds=0.05)
        finally:
            monkeypatch.setattr(os, "killpg", real_killpg)
        assert managed.is_reaped and managed.returncode is not None
        assert len(opened_fds) == 1


def _killpg_suppress(killpg_fn: Callable[[int, int], None], pgid: int) -> None:
    with suppress(OSError):
        killpg_fn(pgid, signal.SIGKILL)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX repeated cancellation test")
async def test_repeated_cancellation_of_terminate_never_reaps_before_final_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    child_pid_file, ready_file = tmp_path / "child.pid", tmp_path / "ready.txt"
    child_code = _sigterm_ignoring_child_code(child_pid_file)
    leader_code = (
        "import os, pathlib, signal, subprocess, sys, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"pathlib.Path({str(ready_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    real_killpg = os.killpg
    saw_sigterm = asyncio.Event()
    sigkill_calls = 0
    managed = await spawn_posix_process_group(
        [sys.executable, "-c", leader_code], cwd=tmp_path
    )
    try:
        await _wait_for_file(ready_file)
        child_pid = int(await _wait_for_file(child_pid_file))
        with _ChildExitProbe(child_pid) as child_probe:

            def on_killpg(_pgid: int, sig: int) -> bool | None:
                nonlocal sigkill_calls
                if sig == signal.SIGTERM:
                    saw_sigterm.set()
                if sig == signal.SIGKILL:
                    sigkill_calls += 1
                    if sigkill_calls == 1:
                        return False
                return None

            timeline, real_killpg, _ = _record_lifecycle(
                monkeypatch, managed, on_killpg=on_killpg
            )
            _record_poll_reaps(monkeypatch, managed, timeline)
            first = asyncio.create_task(
                managed.terminate(
                    timeout_seconds=1.0, term_grace_seconds=5.0, force=False
                )
            )
            await asyncio.wait_for(saw_sigterm.wait(), timeout=2.0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert not managed.is_reaped and sigkill_calls == 1

            saw_sigterm.clear()
            second = asyncio.create_task(
                managed.terminate(
                    timeout_seconds=1.0, term_grace_seconds=5.0, force=False
                )
            )
            await asyncio.wait_for(saw_sigterm.wait(), timeout=2.0)
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
            assert sigkill_calls == 2 and child_probe.is_dead(timeout=1.0)
            assert await managed.terminate(
                timeout_seconds=1.0, term_grace_seconds=0.1, force=True
            )
        _assert_reaped_after_last_signal(timeline, managed.pgid)
        assert managed.is_reaped
    finally:
        if not managed.is_reaped:
            with suppress(OSError):
                real_killpg(managed.pgid, signal.SIGKILL)
            managed.close()


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.name == "nt", reason="POSIX concurrent close bounded failure test"
)
async def test_concurrent_close_releases_monitor_after_unreaped_bounded_terminate_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    opened_fds, closed_fds, _, removed_fds = _spy_monitor_lifecycle(
        monkeypatch, asyncio.get_running_loop()
    )
    real_killpg = os.killpg
    close_results: list[bool] = []
    detached_during_terminate: list[bool] = []
    scheduled = False

    async with _spawn_stdin_gated_group(tmp_path) as (managed, _release_stdin):
        watch_fd = opened_fds[0]

        def suppress_killpg(_pgid: int, sig: int) -> None:
            nonlocal scheduled
            if sig == signal.SIGKILL and not scheduled:
                scheduled = True
                close_results.append(managed.close())
                detached_during_terminate.append(bool(closed_fds or removed_fds))

        monkeypatch.setattr(os, "killpg", suppress_killpg)
        try:
            assert not await managed.terminate(
                timeout_seconds=0.06, term_grace_seconds=0.02, force=True
            )
            assert close_results == [False]
            assert detached_during_terminate == [False]
            assert not managed.is_reaped and managed.returncode is None
            assert removed_fds == [watch_fd] and closed_fds == [watch_fd]
        finally:
            monkeypatch.setattr(os, "killpg", real_killpg)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX concurrent reap guard test")
@pytest.mark.parametrize("cancel_after_close", [False, True])
async def test_concurrent_close_during_term_grace_defers_reap_until_after_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_after_close: bool
) -> None:
    assert sys.platform != "win32"
    child_pid_file, done_file = tmp_path / "child.pid", tmp_path / "done.txt"
    child = _py(_sigterm_ignoring_child_code(child_pid_file, done_file))
    real_killpg = os.killpg
    loop = asyncio.get_running_loop()
    deferred_results: list[bool] = []
    close_ran = asyncio.Event()
    scheduled = False
    managed = await spawn_posix_process_group(
        ["/bin/sh", "-c", f"{child} & exit 0"], cwd=tmp_path
    )
    try:
        child_pid = int(await _wait_for_file(child_pid_file))
        with _ChildExitProbe(child_pid) as child_probe:
            await asyncio.wait_for(managed.wait(), timeout=2.0)

            def try_early_reap() -> None:
                deferred_results.extend((managed.close(), managed.release_on_exit()))
                close_ran.set()

            def on_killpg(_pgid: int, sig: int) -> None:
                nonlocal scheduled
                if sig == signal.SIGTERM and not scheduled:
                    scheduled = True
                    loop.call_soon(try_early_reap)

            timeline, real_killpg, _ = _record_lifecycle(
                monkeypatch, managed, on_killpg=on_killpg
            )
            _record_poll_reaps(monkeypatch, managed, timeline)
            term_task = asyncio.create_task(
                managed.terminate(
                    timeout_seconds=1.0,
                    term_grace_seconds=5.0 if cancel_after_close else 0.1,
                    force=False,
                )
            )
            await asyncio.wait_for(close_ran.wait(), timeout=2.0)
            assert deferred_results == [False, False]
            assert not managed.is_reaped

            if cancel_after_close:
                term_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await term_task
            else:
                assert await term_task

            assert child_probe.is_dead(timeout=1.0) and not done_file.exists()

        sigs = _assert_reaped_after_last_signal(timeline, managed.pgid)
        assert signal.SIGTERM in sigs and signal.SIGKILL in sigs
        assert managed.is_reaped and managed.returncode == 0
    finally:
        if not managed.is_reaped:
            with suppress(OSError):
                real_killpg(managed.pgid, signal.SIGKILL)
            managed.close()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX concurrent sigkill reap guard test")
async def test_concurrent_close_during_sigkill_defers_reap_until_after_second_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    monkeypatch.setattr(sys, "platform", "linux")
    child_pid_file = tmp_path / "child.pid"
    child = _py(_sigterm_ignoring_child_code(child_pid_file))
    real_killpg = os.killpg
    loop = asyncio.get_running_loop()
    close_results: list[bool] = []
    scheduled = False
    managed = await spawn_posix_process_group(
        ["/bin/sh", "-c", f"{child} & exit 0"], cwd=tmp_path
    )
    try:
        child_pid = int(await _wait_for_file(child_pid_file))
        with _ChildExitProbe(child_pid) as child_probe:
            await asyncio.wait_for(managed.wait(), timeout=2.0)

            def try_close() -> None:
                close_results.append(managed.close())

            def on_killpg(_pgid: int, sig: int) -> None:
                nonlocal scheduled
                if sig == signal.SIGKILL and not scheduled:
                    scheduled = True
                    loop.call_soon(try_close)

            timeline, real_killpg, _ = _record_lifecycle(
                monkeypatch, managed, on_killpg=on_killpg
            )
            _record_poll_reaps(monkeypatch, managed, timeline)
            assert await managed.terminate(timeout_seconds=1.0, force=True)
            assert child_probe.is_dead(timeout=1.0)

        assert close_results == [False]
        sigs = _assert_reaped_after_last_signal(timeline, managed.pgid)
        assert sigs == [signal.SIGKILL, signal.SIGKILL]
        assert managed.is_reaped and managed.returncode == 0
    finally:
        if not managed.is_reaped:
            with suppress(OSError):
                real_killpg(managed.pgid, signal.SIGKILL)
            managed.close()
