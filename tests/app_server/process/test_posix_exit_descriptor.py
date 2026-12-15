"""Boundary tests for shared POSIX process-exit descriptor setup."""

from __future__ import annotations

from collections.abc import Sequence
import errno
import os
from pathlib import Path
import select
import subprocess
import sys
import time

import pytest

from vibe.app_server._process import _posix_exit_descriptor
from vibe.app_server._process._posix_exit_descriptor import open_posix_exit_descriptor


class _FakeKqueue:
    def __init__(
        self,
        *,
        fd: int = 99100,
        attach_error: BaseException | None = None,
        poll_error: BaseException | None = None,
        events: Sequence[object] = (object(),),
    ) -> None:
        self._fd = fd
        self._attach_error = attach_error
        self._poll_error = poll_error
        self._events = events
        self.poll_calls = 0
        self.closed = False

    def control(
        self,
        changelist: Sequence[object] | None,
        max_events: int,
        timeout: float | None = None,
    ) -> Sequence[object]:
        del max_events, timeout
        if changelist is not None:
            if self._attach_error is not None:
                raise self._attach_error
            return []
        self.poll_calls += 1
        if self._poll_error is not None:
            raise self._poll_error
        events, self._events = self._events, ()
        return events

    def fileno(self) -> int:
        return self._fd

    def close(self) -> None:
        self.closed = True


def _install_kqueue_attrs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(select, "kevent", lambda *a, **kw: (a, kw), raising=False)
    for attr, default in (
        ("KQ_FILTER_PROC", -5),
        ("KQ_EV_ADD", 1),
        ("KQ_EV_ONESHOT", 16),
        ("KQ_NOTE_EXIT", 0x80000000),
    ):
        monkeypatch.setattr(select, attr, default, raising=False)


def test_returns_none_on_win32(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assert open_posix_exit_descriptor(1234) is None


@pytest.mark.parametrize("bad_pid", [0, -1, False])
def test_rejects_non_positive_pid(bad_pid: int) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX descriptor validation test")
    with pytest.raises(ValueError, match="pid must be positive"):
        open_posix_exit_descriptor(bad_pid)


def _wait_descriptor_ready(
    desc: _posix_exit_descriptor.PosixExitDescriptor, *, timeout: float = 2.0
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if select.select([desc.fd], [], [], 0.05)[0] and desc.read_ready():
            return True
    return False


@pytest.mark.skipif(os.name == "nt", reason="POSIX exit descriptor test")
def test_notifies_on_real_child_exit_without_reaping(tmp_path: Path) -> None:
    proc = subprocess.Popen(
        ["/bin/sh", "-c", "cat >/dev/null"], cwd=tmp_path, stdin=subprocess.PIPE
    )
    assert proc.stdin is not None
    desc = open_posix_exit_descriptor(proc.pid)
    assert desc is not None
    try:
        assert not select.select([desc.fd], [], [], 0.02)[0]
        proc.stdin.close()
        assert _wait_descriptor_ready(desc)
        assert desc.read_ready()
        assert proc.returncode is None
        reaped_pid, status = os.waitpid(proc.pid, os.WNOHANG)
        assert reaped_pid == proc.pid
        proc.returncode = os.waitstatus_to_exitcode(status)
        assert proc.returncode == 0
    finally:
        desc.close()
        if proc.returncode is None:
            proc.kill()
            proc.wait(timeout=2.0)


@pytest.mark.skipif(os.name == "nt", reason="POSIX exit descriptor test")
def test_handles_pre_exited_zombie_and_reaped_pid_without_reaping(
    tmp_path: Path,
) -> None:
    proc = subprocess.Popen(
        ["/bin/sh", "-c", "cat >/dev/null"], cwd=tmp_path, stdin=subprocess.PIPE
    )
    assert proc.stdin is not None
    probe: _posix_exit_descriptor.PosixExitDescriptor | None = (
        open_posix_exit_descriptor(proc.pid)
    )
    assert probe is not None
    zombie_desc: _posix_exit_descriptor.PosixExitDescriptor | None = None
    try:
        proc.stdin.close()
        assert _wait_descriptor_ready(probe)
        probe.close()
        probe = None

        try:
            zombie_desc = open_posix_exit_descriptor(proc.pid)
        except ProcessLookupError:
            pass
        else:
            assert zombie_desc is not None
            assert select.select([zombie_desc.fd], [], [], 0.05)[0]
            assert zombie_desc.read_ready()
            assert zombie_desc.read_ready()

        assert proc.returncode is None
        reaped_pid, status = os.waitpid(proc.pid, os.WNOHANG)
        assert reaped_pid == proc.pid
        proc.returncode = os.waitstatus_to_exitcode(status)
        assert proc.returncode == 0

        with pytest.raises(ProcessLookupError):
            open_posix_exit_descriptor(proc.pid)
    finally:
        if zombie_desc is not None:
            zombie_desc.close()
        if probe is not None:
            probe.close()
        if proc.returncode is None:
            proc.kill()
            proc.wait(timeout=2.0)


@pytest.mark.skipif(os.name == "nt", reason="POSIX kqueue descriptor boundary test")
def test_kqueue_closes_on_attach_error_latches_ready_and_surfaces_read_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "pidfd_open", None, raising=False)
    _install_kqueue_attrs(monkeypatch)

    failing_attach = _FakeKqueue(attach_error=ProcessLookupError(errno.ESRCH, "gone"))
    monkeypatch.setattr(select, "kqueue", lambda: failing_attach, raising=False)
    with pytest.raises(ProcessLookupError):
        open_posix_exit_descriptor(4242)
    assert failing_attach.closed

    oneshot = _FakeKqueue(events=(object(),))
    monkeypatch.setattr(select, "kqueue", lambda: oneshot, raising=False)
    ready_desc = open_posix_exit_descriptor(4242)
    assert ready_desc is not None
    try:
        assert ready_desc.read_ready()
        assert ready_desc.read_ready()
        assert oneshot.poll_calls == 1
    finally:
        ready_desc.close()
    assert oneshot.closed

    failing_read = _FakeKqueue(poll_error=OSError(errno.EBADF, "bad fd"))
    monkeypatch.setattr(select, "kqueue", lambda: failing_read, raising=False)
    desc = open_posix_exit_descriptor(4242)
    assert desc is not None
    try:
        with pytest.raises(OSError, match="bad fd"):
            desc.read_ready()
    finally:
        desc.close()
    assert failing_read.closed


@pytest.mark.skipif(os.name == "nt", reason="POSIX pidfd boundary test")
def test_syscall_fallback_is_opt_in_when_os_pidfd_open_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "pidfd_open", None, raising=False)
    monkeypatch.setattr(select, "kqueue", None, raising=False)

    syscall_calls: list[int] = []
    closed_fds: list[int] = []
    real_close = os.close

    def fake_syscall(pid: int) -> int:
        syscall_calls.append(pid)
        return 99125

    def spy_close(fd: int) -> None:
        if fd == 99125:
            closed_fds.append(fd)
            return
        real_close(fd)

    monkeypatch.setattr(_posix_exit_descriptor, "_pidfd_open_syscall", fake_syscall)
    monkeypatch.setattr(os, "close", spy_close)

    assert open_posix_exit_descriptor(4242) is None
    assert syscall_calls == []

    desc = open_posix_exit_descriptor(4242, allow_linux_syscall_fallback=True)
    assert desc is not None and desc.fd == 99125 and desc.read_ready()
    desc.close()
    assert syscall_calls == [4242] and closed_fds == [99125]
