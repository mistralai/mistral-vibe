"""Focused lifecycle tests for private POSIX process-group ownership."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
import errno
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import threading
import time
from types import MappingProxyType
from typing import Any
import warnings

import pytest

from vibe.app_server._process import _posix_process_group
from vibe.app_server._process._posix_exit_descriptor import (
    PosixExitDescriptor,
    open_posix_exit_descriptor,
)
from vibe.app_server._process._posix_process_group import (
    PosixProcessGroup,
    spawn_posix_process_group,
)

pytestmark = pytest.mark.usefixtures("host_platform")

_LifecycleEvent = tuple[str, int, int, bool]


def _py(script: str) -> str:
    return f'"{sys.executable}" -c "{script.replace(chr(34), chr(92) + chr(34))}"'


def _sigterm_ignoring_child_code(
    child_pid_file: Path, done_file: Path | None = None
) -> str:
    tail = (
        f" pathlib.Path({str(done_file)!r}).write_text('survived')" if done_file else ""
    )
    return (
        "import os, pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); time.sleep(30);{tail}"
    )


async def _wait_for_file(path: Path, *, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and (content := path.read_text(encoding="utf-8").strip()):
            return content
        await asyncio.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {path}")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _leader_is_waitable(pid: int) -> bool:
    if (params := _posix_process_group._waitid_params()) is None:
        return _pid_alive(pid)
    waitid_fn, p_pid, flags = params
    try:
        waitid_fn(p_pid, pid, flags)
        return True
    except ChildProcessError:
        return False


def _install_fake_waitid(
    monkeypatch: pytest.MonkeyPatch, fn: Callable[[int, int, int], object]
) -> None:
    monkeypatch.setattr(os, "waitid", fn, raising=False)
    for attr, val in (
        ("P_PID", 1),
        ("WEXITED", 4),
        ("WNOWAIT", 0x01000000),
        ("WNOHANG", 1),
    ):
        if not hasattr(os, attr):
            monkeypatch.setattr(os, attr, val, raising=False)


_Killpg = Callable[[int, int], None]
_Waitpid = Callable[[int, int], tuple[int, int]]


def _record_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    managed: PosixProcessGroup,
    *,
    on_killpg: Callable[[int, int], bool | None] | None = None,
) -> tuple[list[_LifecycleEvent], _Killpg, _Waitpid]:
    real_killpg, real_waitpid = os.killpg, os.waitpid
    timeline: list[_LifecycleEvent] = []

    def spy_killpg(pgid: int, sig: int) -> None:
        waitable = not managed.is_reaped and _leader_is_waitable(managed.pid)
        timeline.append(("killpg", pgid, sig, waitable))
        if on_killpg is None or on_killpg(pgid, sig) is not False:
            real_killpg(pgid, sig)

    def spy_waitpid(pid: int, options: int) -> tuple[int, int]:
        res = real_waitpid(pid, options)
        if pid == managed.pid and res[0] == managed.pid:
            timeline.append(("reap", pid, options, True))
        return res

    monkeypatch.setattr(os, "killpg", spy_killpg)
    monkeypatch.setattr(os, "waitpid", spy_waitpid)
    return timeline, real_killpg, real_waitpid


def _assert_reaped_after_last_signal(
    timeline: list[_LifecycleEvent], pgid: int
) -> list[int]:
    killpg_events = [e for e in timeline if e[0] == "killpg"]
    reap_indices = [i for i, e in enumerate(timeline) if e[0] == "reap"]
    last_killpg_idx = max(i for i, e in enumerate(timeline) if e[0] == "killpg")
    assert killpg_events
    assert all(ev_pgid == pgid for _, ev_pgid, _, _ in killpg_events)
    assert all(waitable for _, _, _, waitable in killpg_events)
    assert reap_indices == [len(timeline) - 1] and reap_indices[0] > last_killpg_idx
    return [sig for _, _, sig, _ in killpg_events if sig != 0]


class _ChildExitProbe:
    """Detect grandchild exit even while still an unreaped Linux zombie."""

    def __init__(self, pid: int) -> None:
        self._pid, self._exited = pid, False
        self._desc: PosixExitDescriptor | None = None
        try:
            self._desc = open_posix_exit_descriptor(pid)
        except ProcessLookupError:
            self._exited = True
        except OSError:
            self._desc = None

    def is_dead(self, *, timeout: float = 0.0) -> bool:
        if self._exited:
            return True
        if self._desc is not None:
            if select.select([self._desc.fd], [], [], timeout)[0]:
                self._exited = self._desc.read_ready()
            return self._exited
        deadline = time.monotonic() + timeout
        while _pid_alive(self._pid):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
        self._exited = True
        return True

    def __enter__(self) -> _ChildExitProbe:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._desc is not None:
            with suppress(OSError):
                self._desc.close()
            self._desc = None


async def _wait_for_zombie(pid: int, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    if (params := _posix_process_group._waitid_params()) is not None:
        waitid_fn, p_pid, flags = params
        while time.monotonic() < deadline:
            if waitid_fn(p_pid, pid, flags) is not None:
                return
            await asyncio.sleep(0.005)
        raise AssertionError(f"Child {pid} did not reach waitid zombie state")
    while time.monotonic() < deadline:
        try:
            desc = open_posix_exit_descriptor(pid)
        except ProcessLookupError:
            return
        if desc is None:
            pytest.skip("host lacks non-reaping zombie observation")
        desc.close()
        await asyncio.sleep(0.005)
    raise AssertionError(f"Child {pid} did not reach exit-descriptor zombie state")


def _spy_monitor_lifecycle(
    monkeypatch: pytest.MonkeyPatch, loop: asyncio.AbstractEventLoop
) -> tuple[list[int], list[int], list[int], list[int]]:
    real_open, real_add, real_remove = (
        _posix_process_group.open_posix_exit_descriptor,
        loop.add_reader,
        loop.remove_reader,
    )
    res: tuple[list[int], list[int], list[int], list[int]] = ([], [], [], [])
    opened, closed, added, removed = res

    def spy_open(pid: int, **kwargs: Any) -> PosixExitDescriptor | None:
        if (desc := real_open(pid, **kwargs)) is None:
            return None
        opened.append(desc.fd)
        real_close = desc.close
        return PosixExitDescriptor(
            fd=desc.fd,
            close=lambda: (closed.append(desc.fd), real_close())[1],
            read_ready=desc.read_ready,
        )

    monkeypatch.setattr(_posix_process_group, "open_posix_exit_descriptor", spy_open)
    monkeypatch.setattr(
        loop, "add_reader", lambda fd, cb, *a: (added.append(fd), real_add(fd, cb, *a))
    )
    monkeypatch.setattr(
        loop, "remove_reader", lambda fd: (removed.append(fd), real_remove(fd))[1]
    )
    return opened, closed, added, removed


@contextmanager
def _caller_pipe() -> Iterator[tuple[int, int, Callable[[], None]]]:
    read_fd, write_fd = os.pipe()
    write_open = True

    def close_write() -> None:
        nonlocal write_open
        if write_open:
            write_open = False
            os.close(write_fd)

    try:
        os.set_blocking(read_fd, False)
        yield read_fd, write_fd, close_write
    finally:
        with suppress(OSError):
            close_write()
        with suppress(OSError):
            os.close(read_fd)


@asynccontextmanager
async def _spawn_stdin_gated_group(
    tmp_path: Path, *, exit_code: int = 0
) -> AsyncIterator[tuple[PosixProcessGroup, Callable[[], None]]]:
    ready_file = tmp_path / "ready.txt"
    read_fd, write_fd = os.pipe()
    script = (
        f"import pathlib, sys; pathlib.Path({str(ready_file)!r}).write_text('ready'); "
        f"sys.stdin.read(); sys.exit({exit_code})"
    )
    try:
        managed = await spawn_posix_process_group(
            [sys.executable, "-c", script], cwd=tmp_path, stdin=read_fd
        )
    finally:
        os.close(read_fd)

    def release_stdin() -> None:
        nonlocal write_fd
        if write_fd >= 0:
            fd, write_fd = write_fd, -1
            with suppress(OSError):
                os.close(fd)

    try:
        await _wait_for_file(ready_file)
        yield managed, release_stdin
    finally:
        release_stdin()
        if not managed.is_reaped:
            await managed.terminate(timeout_seconds=1.0, force=True)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group ownership test")
@pytest.mark.parametrize("force", [False, True])
async def test_leader_exited_with_live_same_group_child_unreaped_through_last_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    assert sys.platform != "win32"
    child_pid_file, done_file = tmp_path / "child.pid", tmp_path / "done.txt"
    child = _py(_sigterm_ignoring_child_code(child_pid_file, done_file))
    real_killpg = os.killpg
    managed = await spawn_posix_process_group(
        ["/bin/sh", "-c", f"{child} & exit 0"], cwd=tmp_path
    )
    try:
        child_pid = int(await _wait_for_file(child_pid_file))
        with _ChildExitProbe(child_pid) as child_probe:
            await asyncio.wait_for(managed.wait(), timeout=2.0)
            assert not managed.is_reaped and managed.returncode is None
            assert _leader_is_waitable(managed.pid) and not child_probe.is_dead()
            timeline, real_killpg, real_waitpid = _record_lifecycle(
                monkeypatch, managed
            )
            assert await managed.terminate(
                timeout_seconds=1.0, term_grace_seconds=0.1, force=force
            )
            assert child_probe.is_dead(timeout=0.5) and not done_file.exists()

        term_sigs = _assert_reaped_after_last_signal(timeline, managed.pgid)
        if force:
            assert all(s == signal.SIGKILL for s in term_sigs)
        else:
            assert signal.SIGTERM in term_sigs and signal.SIGKILL in term_sigs
        assert managed.is_reaped and managed.returncode == 0
        with pytest.raises(ChildProcessError):
            real_waitpid(managed.pid, os.WNOHANG)

        before_repeat = len(timeline)
        assert await managed.terminate(timeout_seconds=0.5, force=force)
        assert managed.close() and len(timeline) == before_repeat
    finally:
        if not managed.is_reaped:
            with suppress(OSError):
                real_killpg(managed.pgid, signal.SIGKILL)
            managed.close()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX ordinary-exit release test")
@pytest.mark.parametrize("exit_code", [0, 7])
async def test_release_on_exit_reaps_leader_without_signaling_detached_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    assert sys.platform != "win32"
    child_pid_file = tmp_path / "helper.pid"
    helper = _py(
        "import os, pathlib, time; "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    child_pid: int | None = None
    managed = await spawn_posix_process_group(
        ["/bin/sh", "-c", f"{helper} </dev/null >/dev/null 2>&1 & exit {exit_code}"],
        cwd=tmp_path,
    )
    timeline, _, _ = _record_lifecycle(monkeypatch, managed)
    try:
        child_pid = int(await _wait_for_file(child_pid_file))
        with _ChildExitProbe(child_pid) as helper_probe:
            assert await asyncio.wait_for(managed.wait(), timeout=2.0) is None
            assert not managed.is_reaped and managed.returncode is None
            assert managed.release_on_exit()
            assert managed.is_reaped and managed.returncode == exit_code
            assert await asyncio.wait_for(managed.wait(), timeout=2.0) is None
            assert await managed.terminate(timeout_seconds=0.5, force=True)
            assert [e for e in timeline if e[0] == "killpg"] == []
            assert not helper_probe.is_dead(timeout=0.1)
    finally:
        managed.close()
        if child_pid is not None and _pid_alive(child_pid):
            with suppress(OSError):
                os.kill(child_pid, signal.SIGKILL)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX waitid fallback test")
@pytest.mark.parametrize("failure_mode", ["emfile", "add_reader"])
async def test_falls_back_to_waitid_when_descriptor_or_add_reader_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    assert sys.platform != "win32"
    closed: list[int] = []
    polls: list[int] = []
    _install_fake_waitid(
        monkeypatch,
        lambda _idtype, pid, _options: (
            polls.append(pid),
            object() if len(polls) >= 2 else None,
        )[1],
    )

    def _raise(exc: BaseException) -> Any:
        raise exc

    if failure_mode == "emfile":
        emfile = OSError(errno.EMFILE, "Too many open files")
        monkeypatch.setattr(
            _posix_process_group,
            "open_posix_exit_descriptor",
            lambda *_, **__: _raise(emfile),
        )
    else:
        desc = PosixExitDescriptor(fd=99123, close=lambda: closed.append(99123))
        monkeypatch.setattr(
            _posix_process_group, "open_posix_exit_descriptor", lambda *_, **__: desc
        )
        monkeypatch.setattr(
            asyncio.get_running_loop(),
            "add_reader",
            lambda fd, *_: _raise(RuntimeError(f"add_reader failed for {fd}")),
        )

    managed = await spawn_posix_process_group(["/bin/sh", "-c", "exit 0"], cwd=tmp_path)
    try:
        await asyncio.wait_for(managed.wait(), timeout=2.0)
        assert not managed.is_reaped and len(polls) >= 2
        if failure_mode == "add_reader":
            assert closed == [99123]
    finally:
        await managed.terminate(timeout_seconds=1.0, force=True)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX terminal close monitor release test")
async def test_releases_monitor_and_wakes_waiter_when_closed_before_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    opened_fds, closed_fds, added_fds, removed_fds = _spy_monitor_lifecycle(
        monkeypatch, asyncio.get_running_loop()
    )
    real_killpg = os.killpg
    async with _spawn_stdin_gated_group(tmp_path, exit_code=7) as (
        managed,
        release_stdin,
    ):
        watch_fd = opened_fds[0]
        assert added_fds == [watch_fd] and removed_fds == [] and closed_fds == []

        monkeypatch.setattr(os, "killpg", lambda _pgid, _sig: None)
        try:
            assert not await managed.terminate(timeout_seconds=0.05, force=True)
            pending_wait = asyncio.create_task(managed.wait())
            await asyncio.sleep(0)
            assert not managed.close() and not managed.is_reaped
            assert managed.returncode is None
            assert removed_fds == [watch_fd] and closed_fds == [watch_fd]
            with pytest.raises(OSError) as fd_err:
                os.fstat(watch_fd)
            assert fd_err.value.errno == errno.EBADF
            for coro in (pending_wait, managed.wait()):
                with pytest.raises(RuntimeError, match="closed before leader exited"):
                    await asyncio.wait_for(coro, timeout=0.5)

            release_stdin()
            await _wait_for_zombie(managed.pid)
            assert not managed.is_reaped and managed.returncode is None
            if _posix_process_group._waitid_params() is not None:
                assert managed.close()
            else:
                deadline = time.monotonic() + 1.0
                while not managed.close() and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
            assert managed.is_reaped and managed.returncode == 7
        finally:
            monkeypatch.setattr(os, "killpg", real_killpg)


def _controlled_sigterm_ignoring_child_code(
    child_pid_file: Path, stop_marker: Path
) -> str:
    return (
        "import os, pathlib, signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
        f"stop = pathlib.Path({str(stop_marker)!r}); deadline = time.monotonic() + 10.0; "
        "exec('while not stop.exists() and stop.parent.exists() and time.monotonic() < deadline:\\n time.sleep(0.02)')"
    )


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "darwin", reason="Darwin process-group drain timeout test"
)
@pytest.mark.parametrize("force", [False, True])
async def test_preserves_unreaped_leader_for_retry_when_darwin_terminate_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    child_pid_file, stop_marker = tmp_path / "child.pid", tmp_path / "stop.flag"
    child = _py(_controlled_sigterm_ignoring_child_code(child_pid_file, stop_marker))
    managed = await spawn_posix_process_group(
        ["/bin/sh", "-c", f"{child} & exit 0"], cwd=tmp_path
    )
    suppress_signals = True
    try:
        child_pid = int(await _wait_for_file(child_pid_file))
        with _ChildExitProbe(child_pid) as child_probe:
            await asyncio.wait_for(managed.wait(), timeout=2.0)
            timeline, _, _ = _record_lifecycle(
                monkeypatch,
                managed,
                on_killpg=lambda _pgid, _sig: False if suppress_signals else None,
            )
            assert not await managed.terminate(
                timeout_seconds=0.06, term_grace_seconds=0.02, force=force
            )
            assert not managed.is_reaped and managed.returncode is None
            assert _leader_is_waitable(managed.pid) and not child_probe.is_dead()

            suppress_signals = False
            assert await managed.terminate(
                timeout_seconds=1.0, term_grace_seconds=0.05, force=force
            )
            assert child_probe.is_dead(timeout=0.5)

        _assert_reaped_after_last_signal(timeline, managed.pgid)
        assert managed.is_reaped and managed.returncode == 0
    finally:
        stop_marker.write_text("stop", encoding="utf-8")
        managed.close()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX terminate cancellation retry test")
async def test_preserves_unreaped_leader_when_terminate_is_cancelled_with_live_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    child_pid_file, stop_marker = tmp_path / "child.pid", tmp_path / "stop.flag"
    child = _py(_controlled_sigterm_ignoring_child_code(child_pid_file, stop_marker))
    managed = await spawn_posix_process_group(
        ["/bin/sh", "-c", f"{child} & exit 0"], cwd=tmp_path
    )
    saw_sigterm = asyncio.Event()
    suppress_first_kill = True
    try:
        child_pid = int(await _wait_for_file(child_pid_file))
        with _ChildExitProbe(child_pid) as child_probe:
            await asyncio.wait_for(managed.wait(), timeout=2.0)

            def on_killpg(_pgid: int, sig: int) -> bool | None:
                nonlocal suppress_first_kill
                if sig == signal.SIGTERM:
                    saw_sigterm.set()
                if sig == signal.SIGKILL and suppress_first_kill:
                    suppress_first_kill = False
                    return False
                return None

            timeline, _, _ = _record_lifecycle(
                monkeypatch, managed, on_killpg=on_killpg
            )
            term_task = asyncio.create_task(
                managed.terminate(
                    timeout_seconds=1.0, term_grace_seconds=5.0, force=False
                )
            )
            await asyncio.wait_for(saw_sigterm.wait(), timeout=2.0)
            term_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await term_task
            assert not managed.is_reaped and managed.returncode is None
            assert _leader_is_waitable(managed.pid) and not child_probe.is_dead()

            assert await managed.terminate(timeout_seconds=1.0, force=True)
            assert child_probe.is_dead(timeout=0.5)

        sigs = _assert_reaped_after_last_signal(timeline, managed.pgid)
        assert signal.SIGTERM in sigs and signal.SIGKILL in sigs
        assert managed.is_reaped and managed.returncode == 0
    finally:
        stop_marker.write_text("stop", encoding="utf-8")
        managed.close()


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "darwin", reason="Darwin deferred close during timeout test"
)
async def test_reaps_exited_leader_when_close_is_deferred_during_darwin_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child_pid_file, stop_marker = tmp_path / "child.pid", tmp_path / "stop.flag"
    child = _py(_controlled_sigterm_ignoring_child_code(child_pid_file, stop_marker))
    managed = await spawn_posix_process_group(
        ["/bin/sh", "-c", f"{child} & exit 0"], cwd=tmp_path
    )
    close_results: list[bool] = []
    try:
        await _wait_for_file(child_pid_file)
        await asyncio.wait_for(managed.wait(), timeout=2.0)

        def on_killpg(_pgid: int, _sig: int) -> bool:
            if not close_results:
                close_results.append(managed.close())
            return False

        _record_lifecycle(monkeypatch, managed, on_killpg=on_killpg)
        assert not await managed.terminate(timeout_seconds=0.06, force=True)
        assert close_results == [False]
        assert managed.is_reaped and managed.returncode == 0
    finally:
        stop_marker.write_text("stop", encoding="utf-8")
        managed.close()


def _cleanup_live_test_group(
    pid: int, real_killpg: _Killpg, real_waitpid: _Waitpid
) -> None:
    """Reap an exited test leader without signaling, or kill and reap if still live."""
    try:
        reaped_pid, _ = real_waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return
    if reaped_pid == pid:
        return
    with suppress(OSError):
        real_killpg(pid, signal.SIGKILL)
    with suppress(ChildProcessError):
        real_waitpid(pid, 0)


def _assert_popen_finalizer_disarmed(proc: subprocess.Popen[Any]) -> None:
    """Verify Popen.__del__ neither warns nor enqueues into subprocess._active."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        proc.__del__()
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]
    active = getattr(subprocess, "_active", None)
    if active is not None:
        assert proc not in active


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership-loss signal guard test")
@pytest.mark.parametrize(
    ("mode", "platform_name", "expected_signal_names"),
    [
        ("active_term", "linux", ["SIGTERM"]),
        ("active_force", "linux", ["SIGKILL"]),
        ("active_force", "darwin", ["SIGKILL"]),
        ("closed_force", "linux", ["SIGKILL"]),
        ("wait", "linux", []),
    ],
)
async def test_stops_signaling_and_disarms_finalizer_after_waitid_ownership_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    platform_name: str,
    expected_signal_names: list[str],
) -> None:
    assert sys.platform != "win32"
    expected_signals: list[int] = [
        getattr(signal, name) for name in expected_signal_names
    ]
    real_popen, real_killpg, real_waitpid = subprocess.Popen, os.killpg, os.waitpid
    spawned: list[subprocess.Popen[Any]] = []
    fail_waitid = False

    def spy_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    def fake_waitid(_idtype: int, _pid: int, _options: int) -> object:
        if fail_waitid:
            raise ChildProcessError(errno.ECHILD, "No child processes")
        return None

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    monkeypatch.setattr(sys, "platform", platform_name)
    _install_fake_waitid(monkeypatch, fake_waitid)

    async with _spawn_stdin_gated_group(tmp_path) as (managed, release_stdin):
        signals_sent: list[tuple[int, int]] = []
        reaped = False
        monkeypatch.setattr(
            os, "killpg", lambda pgid, sig: signals_sent.append((pgid, sig))
        )
        try:
            if mode == "closed_force":
                assert not managed.close()
            fail_waitid = True
            if mode == "wait":
                with pytest.raises(ChildProcessError):
                    await managed.wait()
                assert not await managed.terminate(timeout_seconds=0.1, force=False)
            elif mode == "active_term":
                assert not await managed.terminate(
                    timeout_seconds=0.2, term_grace_seconds=0.05, force=False
                )
            else:
                assert not await managed.terminate(timeout_seconds=0.1, force=True)

            assert signals_sent == [(managed.pgid, sig) for sig in expected_signals]
            assert not await managed.terminate(timeout_seconds=0.1, force=True)
            assert not managed.close()
            assert not managed.is_reaped and managed.returncode is None
            assert signals_sent == [(managed.pgid, sig) for sig in expected_signals]

            # Let the real child exit to an unreaped zombie, then prove Popen.__del__
            # neither warns nor calls kernel waitpid() on its PID.
            assert len(spawned) == 1
            proc = spawned[0]
            with _ChildExitProbe(managed.pid) as probe:
                release_stdin()
                assert probe.is_dead(timeout=2.0)
            _assert_popen_finalizer_disarmed(proc)
            reaped_pid, _ = real_waitpid(managed.pid, 0)
            assert reaped_pid == managed.pid
            reaped = True
        finally:
            monkeypatch.setattr(os, "killpg", real_killpg)
            release_stdin()
            if not reaped:
                _cleanup_live_test_group(managed.pid, real_killpg, real_waitpid)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX real foreign-reap ownership test")
@pytest.mark.parametrize("reap_via_popen", [False, True])
async def test_disarms_finalizer_without_signaling_after_real_foreign_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reap_via_popen: bool
) -> None:
    assert sys.platform != "win32"
    loop = asyncio.get_running_loop()
    real_killpg, real_waitpid = os.killpg, os.waitpid
    signals_sent: list[tuple[int, int]] = []
    reaped = False
    proc = subprocess.Popen(
        ["/bin/sh", "-c", "exit 0"], cwd=tmp_path, start_new_session=True
    )
    try:
        if reap_via_popen:
            assert proc.wait(timeout=2.0) == 0
        else:
            reaped_pid, _ = real_waitpid(proc.pid, 0)
            assert reaped_pid == proc.pid
            assert proc.returncode is None
        reaped = True

        monkeypatch.setattr(
            os, "killpg", lambda pgid, sig: signals_sent.append((pgid, sig))
        )
        with pytest.raises((ProcessLookupError, ChildProcessError)):
            managed = PosixProcessGroup(proc, loop)
            await asyncio.wait_for(managed.wait(), timeout=1.0)

        assert signals_sent == []
        assert proc.returncode == (0 if reap_via_popen else sys.maxsize)
        _assert_popen_finalizer_disarmed(proc)
    finally:
        monkeypatch.setattr(os, "killpg", real_killpg)
        if not reaped:
            _cleanup_live_test_group(proc.pid, real_killpg, real_waitpid)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX watcher-setup EMFILE cleanup test")
async def test_kills_descendant_and_reaps_leader_when_watcher_setup_fails_with_emfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sys.platform != "win32"
    real_popen, real_waitpid = subprocess.Popen, os.waitpid
    child_pid_file = tmp_path / "child.pid"
    child = _py(
        "import os, pathlib, time; "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    spawned: list[subprocess.Popen[Any]] = []
    child_pid: int | None = None
    child_probe: _ChildExitProbe | None = None

    def spy_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    def fail_open_after_child_starts(
        _pid: int, **_kwargs: object
    ) -> PosixExitDescriptor | None:
        nonlocal child_pid, child_probe
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if child_pid_file.is_file() and (
                text := child_pid_file.read_text(encoding="utf-8").strip()
            ):
                child_pid = int(text)
                child_probe = _ChildExitProbe(child_pid)
                break
            time.sleep(0.01)
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    monkeypatch.setattr(_posix_process_group, "_waitid_params", lambda: None)
    monkeypatch.setattr(
        _posix_process_group, "open_posix_exit_descriptor", fail_open_after_child_starts
    )

    try:
        with pytest.raises(RuntimeError, match="cannot monitor POSIX process exit"):
            await spawn_posix_process_group(
                ["/bin/sh", "-c", f"{child} & exec sleep 30"], cwd=tmp_path
            )

        assert len(spawned) == 1
        assert child_pid is not None and child_probe is not None
        assert child_probe.is_dead(timeout=1.0)
        assert spawned[0].returncode is not None
        with pytest.raises(ChildProcessError):
            real_waitpid(spawned[0].pid, os.WNOHANG)
    finally:
        if child_probe is not None:
            child_probe.__exit__(None, None, None)
        if child_pid is not None and _pid_alive(child_pid):
            with suppress(OSError):
                os.kill(child_pid, signal.SIGKILL)


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.name == "nt", reason="POSIX spawn constructor ownership-loss cleanup test"
)
@pytest.mark.parametrize(
    ("case", "expected_error", "expected_errno", "expect_signal"),
    [
        ("no_waitid_esrch", ProcessLookupError, errno.ESRCH, False),
        ("no_waitid_eperm", PermissionError, errno.EPERM, False),
        ("waitid_after_esrch", ChildProcessError, errno.ECHILD, False),
        ("waitid_after_descriptor", ChildProcessError, errno.ECHILD, False),
        ("no_waitid_esrch_non_loss", OSError, errno.EINVAL, True),
        ("waitid_esrch_non_loss", OSError, errno.EINVAL, True),
    ],
)
async def test_spawn_skips_group_signal_only_when_constructor_establishes_ownership_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_error: type[OSError],
    expected_errno: int,
    expect_signal: bool,
) -> None:
    assert sys.platform != "win32"
    loop = asyncio.get_running_loop()
    real_popen, real_kill, real_killpg, real_waitpid = (
        subprocess.Popen,
        os.kill,
        os.killpg,
        os.waitpid,
    )
    spawned: list[subprocess.Popen[Any]] = []
    signals_sent: list[tuple[int, int]] = []
    removed_fds: list[int] = []
    closed_fds: list[int] = []

    def spy_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    def spy_killpg(pgid: int, sig: int) -> None:
        signals_sent.append((pgid, sig))
        if expect_signal:
            real_killpg(pgid, sig)

    def raise_esrch(_pid: int, **_kwargs: object) -> PosixExitDescriptor | None:
        raise ProcessLookupError(errno.ESRCH, "No such process")

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    monkeypatch.setattr(os, "killpg", spy_killpg)

    if case == "waitid_after_descriptor":
        monkeypatch.setattr(
            _posix_process_group,
            "open_posix_exit_descriptor",
            lambda _pid, **_kw: PosixExitDescriptor(
                fd=99125, close=lambda: closed_fds.append(99125)
            ),
        )
        monkeypatch.setattr(loop, "add_reader", lambda _fd, _cb, *_a: None)
        monkeypatch.setattr(
            loop, "remove_reader", lambda fd: (removed_fds.append(fd), True)[1]
        )
    else:
        monkeypatch.setattr(
            _posix_process_group, "open_posix_exit_descriptor", raise_esrch
        )

    if case.startswith("no_waitid_"):
        probe_error: OSError = (
            ProcessLookupError(errno.ESRCH, "No such process")
            if case == "no_waitid_esrch"
            else PermissionError(errno.EPERM, "Operation not permitted")
            if case == "no_waitid_eperm"
            else OSError(errno.EINVAL, "Invalid argument")
        )

        def fake_kill(pid: int, sig: int) -> None:
            if spawned and pid == spawned[-1].pid and sig == 0:
                raise probe_error
            real_kill(pid, sig)

        monkeypatch.setattr(_posix_process_group, "_waitid_params", lambda: None)
        monkeypatch.setattr(os, "kill", fake_kill)
    else:
        waitid_error: OSError = (
            ChildProcessError(errno.ECHILD, "No child processes")
            if not expect_signal
            else OSError(errno.EINVAL, "Invalid argument")
        )

        def fake_waitid(_idtype: int, _pid: int, _options: int) -> object:
            raise waitid_error

        _install_fake_waitid(monkeypatch, fake_waitid)

    reaped_pids: set[int] = set()
    try:
        with _caller_pipe() as (read_fd, write_fd, close_write):
            with pytest.raises(expected_error) as exc_info:
                await spawn_posix_process_group(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    cwd=tmp_path,
                    stdout=write_fd,
                )
            assert exc_info.value.errno == expected_errno

            assert len(spawned) == 1
            proc = spawned[0]
            assert proc.stdout is None
            close_write()
            if expect_signal:
                assert signals_sent == [(proc.pid, signal.SIGKILL)]
                assert proc.returncode is not None
                with pytest.raises(ChildProcessError):
                    real_waitpid(proc.pid, os.WNOHANG)
                assert os.read(read_fd, 16) == b""
                reaped_pids.add(proc.pid)
            else:
                assert signals_sent == []
                assert proc.returncode == sys.maxsize
                _assert_popen_finalizer_disarmed(proc)
                if case == "waitid_after_descriptor":
                    assert removed_fds == [99125] and closed_fds == [99125]
    finally:
        monkeypatch.setattr(os, "kill", real_kill)
        monkeypatch.setattr(os, "killpg", real_killpg)
        for proc in spawned:
            if proc.pid not in reaped_pids:
                _cleanup_live_test_group(proc.pid, real_killpg, real_waitpid)


@pytest.mark.asyncio
async def test_spawn_on_win32_raises_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(OSError, match="only available on POSIX"):
        await spawn_posix_process_group(["echo", "hi"])


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX executor spawn offload test")
async def test_spawn_offloads_popen_off_event_loop_and_attaches_on_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    real_popen = subprocess.Popen
    real_open_desc = _posix_process_group.open_posix_exit_descriptor
    popen_threads: list[int] = []
    popen_on_loop: list[bool] = []
    attach_threads: list[int] = []

    def spy_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        popen_threads.append(threading.get_ident())
        try:
            asyncio.get_running_loop()
            popen_on_loop.append(True)
        except RuntimeError:
            popen_on_loop.append(False)
        return real_popen(*args, **kwargs)

    def spy_open_desc(pid: int, **kwargs: Any) -> PosixExitDescriptor | None:
        attach_threads.append(threading.get_ident())
        return real_open_desc(pid, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    monkeypatch.setattr(
        _posix_process_group, "open_posix_exit_descriptor", spy_open_desc
    )

    managed = await spawn_posix_process_group(["/bin/sh", "-c", "exit 0"], cwd=tmp_path)
    try:
        await managed.wait()
    finally:
        managed.release_on_exit()

    assert managed.returncode == 0
    assert len(popen_threads) == 1 and popen_threads[0] != loop_thread
    assert popen_on_loop == [False]
    assert attach_threads == [loop_thread]
    assert managed._loop is loop


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX delayed spawn cancellation test")
async def test_cancelled_delayed_spawn_keeps_pipe_open_and_leaves_no_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_popen, real_killpg, real_waitpid = subprocess.Popen, os.killpg, os.waitpid
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    entered = threading.Event()
    release = threading.Event()
    events: list[str] = []
    spawned: list[subprocess.Popen[Any]] = []

    def delayed_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        events.append("popen_entered")
        entered.set()
        assert release.wait(timeout=5.0), "test timed out waiting to release Popen"
        # Caller must not close stdout write_fd before Popen finishes inheriting it.
        os.fstat(write_fd)
        events.append("popen_fd_still_open")
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        events.append("popen_returned")
        return proc

    monkeypatch.setattr(subprocess, "Popen", delayed_popen)

    async def caller() -> None:
        nonlocal write_fd
        try:
            await spawn_posix_process_group(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=tmp_path,
                stdout=write_fd,
            )
        finally:
            if write_fd >= 0:
                os.close(write_fd)
                write_fd = -1
                events.append("caller_closed_write_fd")

    task = asyncio.create_task(caller())
    try:
        deadline = time.monotonic() + 3.0
        while not entered.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert entered.is_set(), "Popen never started off the event loop"

        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done(), "caller returned before worker-thread Popen finished"
        assert "caller_closed_write_fd" not in events

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert events == [
            "popen_entered",
            "popen_fd_still_open",
            "popen_returned",
            "caller_closed_write_fd",
        ]
        assert len(spawned) == 1
        proc = spawned[0]
        assert proc.returncode is not None
        assert not _pid_alive(proc.pid)
        with pytest.raises(ChildProcessError):
            real_waitpid(proc.pid, os.WNOHANG)
        assert os.read(read_fd, 16) == b""
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with suppress(BaseException):
                await task
        if write_fd >= 0:
            with suppress(OSError):
                os.close(write_fd)
        with suppress(OSError):
            os.close(read_fd)
        for proc in spawned:
            if proc.returncode is None:
                _cleanup_live_test_group(proc.pid, real_killpg, real_waitpid)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process group test")
@pytest.mark.parametrize(
    ("stdin", "stdout", "stderr"),
    [
        (subprocess.PIPE, None, None),
        (subprocess.DEVNULL, subprocess.PIPE, None),
        (subprocess.DEVNULL, None, subprocess.PIPE),
    ],
    ids=["stdin", "stdout", "stderr"],
)
async def test_rejects_pipe_stdio_before_spawning_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdin: int | None,
    stdout: int | None,
    stderr: int | None,
) -> None:
    popen_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fail_if_spawned(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        popen_calls.append((args, kwargs))
        raise AssertionError("subprocess.Popen must not be called for PIPE stdio")

    monkeypatch.setattr(subprocess, "Popen", fail_if_spawned)

    with pytest.raises(ValueError, match=r"subprocess\.PIPE"):
        await spawn_posix_process_group(
            ["echo", "hi"], cwd=tmp_path, stdin=stdin, stdout=stdout, stderr=stderr
        )

    assert popen_calls == []


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process group test")
async def test_preserves_caller_owned_capture_fds(tmp_path: Path) -> None:
    script = (
        "import sys; "
        "sys.stdout.buffer.write(b'out'); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'err'); sys.stderr.buffer.flush()"
    )
    with (
        _caller_pipe() as (out_read, out_write, close_out_write),
        _caller_pipe() as (err_read, err_write, close_err_write),
    ):
        managed = await spawn_posix_process_group(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            stdout=out_write,
            stderr=err_write,
        )
        try:
            close_out_write()
            close_err_write()
            await managed.wait()
            assert managed.release_on_exit()
        finally:
            managed.close()

        assert managed.returncode == 0
        assert os.read(out_read, 64) == b"out"
        assert os.read(out_read, 64) == b""
        assert os.read(err_read, 64) == b"err"
        assert os.read(err_read, 64) == b""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process group test")
def test_isolates_devnull_stdin_from_readable_parent_stdin(tmp_path: Path) -> None:
    child_script = (
        "import sys; data = sys.stdin.buffer.read(); sys.exit(0 if data == b'' else 11)"
    )
    helper_script = (
        "import asyncio, sys\n"
        "from vibe.app_server._process._posix_process_group import (\n"
        "    spawn_posix_process_group,\n"
        ")\n"
        "async def main() -> None:\n"
        "    managed = await spawn_posix_process_group("
        f"[sys.executable, '-c', {child_script!r}], cwd={str(tmp_path)!r})\n"
        "    try:\n"
        "        await managed.wait()\n"
        "        released = managed.release_on_exit()\n"
        "    finally:\n"
        "        managed.close()\n"
        "    if not released or managed.returncode != 0:\n"
        "        raise SystemExit(f'child failed: rc={managed.returncode}')\n"
        "asyncio.run(main())\n"
        "parent_stdin = sys.stdin.buffer.read()\n"
        "if parent_stdin != b'parent-stdin':\n"
        "    raise SystemExit(f'parent stdin mutated: {parent_stdin!r}')\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    result = subprocess.run(
        [sys.executable, "-c", helper_script],
        input=b"parent-stdin",
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process group test")
async def test_spawn_posix_process_group_forwards_explicit_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIBE_AMBIENT_ONLY", "host")
    out = tmp_path / "env.txt"
    cmd = f'printf "%s|%s" "$VIBE_CLIENT" "${{VIBE_AMBIENT_ONLY:-u}}" > {out}'
    env = MappingProxyType({"VIBE_CLIENT": "ok", "PATH": os.environ["PATH"]})
    group = await spawn_posix_process_group(cmd, cwd=tmp_path, env=env)
    try:
        await group.wait()
        assert group.release_on_exit() and group.returncode == 0
    finally:
        group.close()
    assert out.read_text(encoding="utf-8") == "ok|u"
