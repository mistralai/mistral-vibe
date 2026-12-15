"""Behavioral tests for bounded in-memory POSIX two-pipe output capture."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import os
import threading
import time
from typing import BinaryIO

import pytest

from tests.app_server._fd_leaks import assert_no_new_fds, snapshot_open_fds
from vibe.app_server import _posix_output_capture
from vibe.app_server._posix_output_capture import PosixOutputCapture
from vibe.app_server._posix_output_discard import (
    DiscardHandoffError,
    DiscardHandoffResult,
    launch_discard_helper,
)

_POSIX_ONLY = pytest.mark.skipif(
    os.name == "nt", reason="PosixOutputCapture requires POSIX"
)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _forbid_helper(monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    def _fail(*_a: object, **_k: object) -> object:
        raise AssertionError(reason)

    monkeypatch.setattr(_posix_output_capture, "launch_discard_helper", _fail)


@contextmanager
def _open_capture(
    *, limit_bytes: int, max_output_bytes: int = 512
) -> Iterator[tuple[PosixOutputCapture, BinaryIO, BinaryIO]]:
    before_fds = snapshot_open_fds()
    capture = PosixOutputCapture.open(
        asyncio.get_running_loop(),
        limit_bytes=limit_bytes,
        max_output_bytes=max_output_bytes,
    )
    try:
        with (
            os.fdopen(os.dup(capture.stdout_write_fd), "wb", buffering=0) as out_w,
            os.fdopen(os.dup(capture.stderr_write_fd), "wb", buffering=0) as err_w,
        ):
            capture.start_reading()
            capture.close_write_ends()
            yield capture, out_w, err_w
    finally:
        capture.abort_close()
    assert_no_new_fds(before_fds)


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_captures_bounded_head_tail_in_memory_without_spawning_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_helper(monkeypatch, "helper must not spawn when pipes reach EOF")
    payload = b"HEAD:" + b"x" * 180 + b":TAIL"
    with _open_capture(limit_bytes=200_000, max_output_bytes=100) as (
        capture,
        out_w,
        err_w,
    ):
        _write_all(out_w.fileno(), payload)
        _write_all(err_w.fileno(), b"warn\n")
        out_w.close()
        err_w.close()
        writers_left = await capture.finish_and_handoff(grace_seconds=0.5)
        (stdout, out_trunc), (stderr, err_trunc) = capture.read_outputs()

    expected_marker = f"\n[... {len(payload) - 100} bytes omitted ...]\n"
    assert writers_left is False
    assert out_trunc is True
    assert stdout.startswith("HEAD:" + "x" * 45)
    assert stdout.endswith("x" * 45 + ":TAIL")
    assert expected_marker in stdout
    assert len(stdout) == 100 + len(expected_marker)
    assert (stderr, err_trunc) == ("warn\n", False)


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_trips_limit_hit_without_starving_sibling_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_helper(monkeypatch, "closed pipes must not spawn discard helper")
    with _open_capture(limit_bytes=128 * 1024, max_output_bytes=1024) as (
        capture,
        out_w,
        err_w,
    ):
        os.set_blocking(out_w.fileno(), False)
        _write_all(err_w.fileno(), b"sibling-stderr\n")
        written = 0
        chunk = b"a" * 8192
        while written < 192 * 1024 and not capture.limit_hit.is_set():
            try:
                written += os.write(out_w.fileno(), chunk)
            except BlockingIOError:
                await asyncio.sleep(0.005)
            else:
                await asyncio.sleep(0)
        await asyncio.wait_for(capture.limit_hit.wait(), timeout=2.0)
        out_w.close()
        err_w.close()
        writers_left = await capture.finish_and_handoff(grace_seconds=0.5)
        (stdout, out_trunc), (stderr, err_trunc) = capture.read_outputs()

    assert writers_left is False
    assert out_trunc is True
    assert stdout.startswith("aaaa")
    assert (stderr, err_trunc) == ("sibling-stderr\n", False)


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_observes_eof_during_grace_on_over_limit_closed_pipe_without_spawning_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_helper(monkeypatch, "closed over-limit pipe must not spawn discard helper")
    with _open_capture(limit_bytes=4096) as (capture, out_w, err_w):
        _write_all(out_w.fileno(), b"x" * 5000)
        await asyncio.wait_for(capture.limit_hit.wait(), timeout=2.0)
        # Buffered tail arrives after live limit paused the reader, then pipe closes.
        _write_all(out_w.fileno(), b"tail" * 500)
        out_w.close()
        err_w.close()
        writers_left = await capture.finish_and_handoff(grace_seconds=0.5)

    assert writers_left is False


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("flood_grace", [False, True])
async def test_hands_open_pipe_to_discard_helper_after_grace_and_keeps_draining(
    flood_grace: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")
    spawned: list[DiscardHandoffResult] = []
    real_launch = launch_discard_helper

    def spy_launch(read_fds: list[int]) -> DiscardHandoffResult:
        res = real_launch(read_fds)
        spawned.append(res)
        return res

    monkeypatch.setattr(_posix_output_capture, "launch_discard_helper", spy_launch)
    writer_stop = threading.Event()
    writer_thread: threading.Thread | None = None
    with _open_capture(limit_bytes=8 * 1024 * 1024) as (capture, out_w, err_w):
        try:
            err_w.close()
            if flood_grace:

                def _flood() -> None:
                    chunk = b"g" * 50_000
                    while not writer_stop.is_set():
                        try:
                            _write_all(out_w.fileno(), chunk)
                        except (OSError, ValueError):
                            break

                writer_thread = threading.Thread(target=_flood, daemon=True)
                writer_thread.start()

            started = time.monotonic()
            writers_left = await capture.finish_and_handoff(
                grace_seconds=2.0 if flood_grace else 0.05
            )
            elapsed = time.monotonic() - started
            writer_stop.set()
            if writer_thread is not None:
                writer_thread.join(timeout=2.0)

            if flood_grace:
                assert elapsed < 1.0
                (stdout, stdout_truncated), _ = capture.read_outputs()
                assert stdout_truncated is True
                assert f"[... {1024 * 1024 - 512} bytes omitted ...]" in stdout

            # Write 1 MiB after handoff to prove the detached helper actively drains.
            _write_all(out_w.fileno(), b"d" * (1024 * 1024))
            out_w.close()
            assert len(spawned) == 1
            assert spawned[0].process.wait(timeout=2.0) == 0
        finally:
            writer_stop.set()
            if writer_thread is not None:
                writer_thread.join(timeout=2.0)

    assert writers_left is True


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_observes_eof_with_zero_grace_without_spawning_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_helper(
        monkeypatch, "closed pipes must not spawn discard helper on zero grace"
    )
    with _open_capture(limit_bytes=64 * 1024) as (capture, out_w, err_w):
        _write_all(out_w.fileno(), b"final-bytes\n")
        out_w.close()
        err_w.close()
        writers_left = await capture.finish_and_handoff(grace_seconds=0.0)
        (stdout, _), _ = capture.read_outputs()

    assert writers_left is False
    assert stdout == "final-bytes\n"


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("fail_handoff", [False, True])
async def test_hands_off_synchronously_when_cancelled_during_grace(
    fail_handoff: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed_by_handoff: list[int] = []

    def fake_launch(read_fds: list[int]) -> object:
        for fd in read_fds:
            os.close(fd)
            closed_by_handoff.append(fd)
        if fail_handoff:
            raise DiscardHandoffError("simulated handoff failure")
        return None

    monkeypatch.setattr(_posix_output_capture, "launch_discard_helper", fake_launch)
    with _open_capture(limit_bytes=64 * 1024) as (capture, _out_w, err_w):
        err_w.close()
        task = asyncio.create_task(capture.finish_and_handoff(grace_seconds=5.0))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await asyncio.wait_for(task, timeout=2.0)
        if fail_handoff:
            assert isinstance(exc_info.value.__cause__, DiscardHandoffError)

    assert len(closed_by_handoff) == 1


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_cleans_up_fds_on_partial_setup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before_fds = snapshot_open_fds()
    real_pipe = os.pipe
    calls = 0

    def fail_second_pipe() -> tuple[int, int]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("EMFILE")
        return real_pipe()

    monkeypatch.setattr(os, "pipe", fail_second_pipe)
    with pytest.raises(OSError, match="EMFILE"):
        PosixOutputCapture.open(asyncio.get_running_loop(), limit_bytes=1024)
    assert_no_new_fds(before_fds)
    monkeypatch.undo()

    loop = asyncio.get_running_loop()
    capture = PosixOutputCapture.open(loop, limit_bytes=1024)

    def fail_add_reader(*_a: object, **_k: object) -> None:
        raise OSError("add_reader failed")

    monkeypatch.setattr(loop, "add_reader", fail_add_reader)
    with pytest.raises(OSError, match="add_reader failed"):
        capture.start_reading()
    assert_no_new_fds(before_fds)
