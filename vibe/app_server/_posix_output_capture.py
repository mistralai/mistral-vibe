"""Private async POSIX two-pipe output capture with bounded in-memory buffers.

Drains foreground shell stdout and stderr on the event loop in single 64 KiB
chunks into fixed head/tail memory buffers (zero temp files), trips
``limit_hit`` if a live stream passes ``limit_bytes``, and after the shell
exits or is stopped hands any still-open pipe read ends to
``launch_discard_helper``. An ``on_output`` callback, when given, also gets
each chunk kept, with the name of its stream, as it is read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import os

from vibe.app_server._posix_output_discard import launch_discard_helper

_PIPE_CHUNK_BYTES = 64 * 1024
_PIPE_DRAIN_BYTES = 1024 * 1024
_DEFAULT_MAX_OUTPUT_BYTES = 64_000


class _BoundedStreamBuffer:
    """Keep up to ``max_bytes`` in memory as exact head/tail around an omission marker."""

    __slots__ = ("_head", "_max_bytes", "_tail", "_total_bytes", "_truncated")

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._head = bytearray()
        self._tail = bytearray()
        self._total_bytes = 0
        self._truncated = False

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def append(self, data: bytes) -> None:
        if not data:
            return
        self._total_bytes += len(data)
        kept = self._max_bytes // 2
        if not self._truncated:
            if len(self._head) + len(data) <= self._max_bytes:
                self._head.extend(data)
                return
            combined = bytes(self._head) + data
            self._head = bytearray(combined[:kept])
            self._tail = bytearray(combined[-kept:]) if kept else bytearray()
            self._truncated = True
            return
        if not kept:
            return
        if len(data) >= kept:
            self._tail = bytearray(data[-kept:])
            return
        overflow = len(self._tail) + len(data) - kept
        if overflow > 0:
            del self._tail[:overflow]
        self._tail.extend(data)

    def decode(self) -> tuple[str, bool]:
        if not self._truncated:
            return self._head.decode("utf-8", errors="replace"), False
        omitted = self._total_bytes - len(self._head) - len(self._tail)
        marker = f"\n[... {omitted} bytes omitted ...]\n"
        payload = bytes(self._head) + marker.encode() + bytes(self._tail)
        return payload.decode("utf-8", errors="replace"), True


@dataclass(slots=True)
class _StreamState:
    read_fd: int | None
    write_fd: int | None
    buffer: _BoundedStreamBuffer
    over_limit: bool = False
    grace_bytes: int = 0
    eof: bool = False
    paused_for_grace: bool = False
    reader_registered: bool = False


class PosixOutputCapture:
    """Bounded in-memory two-pipe capture with post-exit detached-writer handoff."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        stdout_stream: _StreamState,
        stderr_stream: _StreamState,
        *,
        limit_bytes: int,
        on_output: Callable[[str, bytes], None] | None = None,
    ) -> None:
        self._loop = loop
        self._streams = (stdout_stream, stderr_stream)
        self._limit_bytes = limit_bytes
        self._on_output = on_output
        self._draining_for_stop = False
        self._post_exit = False
        self.limit_hit = asyncio.Event()
        self._grace_done = asyncio.Event()

    @classmethod
    def open(
        cls,
        loop: asyncio.AbstractEventLoop,
        *,
        limit_bytes: int,
        max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
        on_output: Callable[[str, bytes], None] | None = None,
    ) -> PosixOutputCapture:
        if os.name == "nt":
            raise OSError("PosixOutputCapture is only supported on POSIX")
        if limit_bytes < 1:
            raise ValueError("limit_bytes must be a positive integer")
        if max_output_bytes < 1:
            raise ValueError("max_output_bytes must be a positive integer")
        opened: list[tuple[int, int]] = []
        try:
            for _ in range(2):
                read_fd, write_fd = os.pipe()
                opened.append((read_fd, write_fd))
                os.set_blocking(read_fd, False)
        except BaseException:
            for fds in opened:
                for fd in fds:
                    with suppress(OSError):
                        os.close(fd)
            raise
        (out_r, out_w), (err_r, err_w) = opened
        return cls(
            loop,
            _StreamState(out_r, out_w, _BoundedStreamBuffer(max_output_bytes)),
            _StreamState(err_r, err_w, _BoundedStreamBuffer(max_output_bytes)),
            limit_bytes=limit_bytes,
            on_output=on_output,
        )

    @property
    def stdout_write_fd(self) -> int:
        assert self._streams[0].write_fd is not None
        return self._streams[0].write_fd

    @property
    def stderr_write_fd(self) -> int:
        assert self._streams[1].write_fd is not None
        return self._streams[1].write_fd

    def close_write_ends(self) -> None:
        for stream in self._streams:
            if (fd := stream.write_fd) is not None:
                stream.write_fd = None
                with suppress(OSError):
                    os.close(fd)

    def start_reading(self) -> None:
        try:
            for stream in self._streams:
                if stream.read_fd is not None:
                    self._loop.add_reader(stream.read_fd, self._on_readable, stream)
                    stream.reader_registered = True
        except BaseException:
            self.abort_close()
            raise

    def read_outputs(self) -> tuple[tuple[str, bool], tuple[str, bool]]:
        return self._streams[0].buffer.decode(), self._streams[1].buffer.decode()

    def _detach_reader(self, stream: _StreamState) -> None:
        if stream.reader_registered and stream.read_fd is not None:
            stream.reader_registered = False
            with suppress(OSError, RuntimeError):
                self._loop.remove_reader(stream.read_fd)

    def _close_read_end(self, stream: _StreamState) -> None:
        self._detach_reader(stream)
        if (fd := stream.read_fd) is not None:
            stream.read_fd = None
            with suppress(OSError):
                os.close(fd)

    def _mark_eof(self, stream: _StreamState) -> None:
        stream.eof = True
        self._close_read_end(stream)
        self._update_grace_done()

    def _record_chunk(self, stream: _StreamState, data: bytes) -> None:
        if stream.over_limit:
            return
        if self._on_output is not None:
            self._on_output("stdout" if stream is self._streams[0] else "stderr", data)
        stream.buffer.append(data)
        if stream.buffer.total_bytes > self._limit_bytes:
            stream.over_limit = True

    def _update_grace_done(self) -> None:
        if self._post_exit and all(s.eof or s.paused_for_grace for s in self._streams):
            self._grace_done.set()

    def _on_readable(self, stream: _StreamState) -> None:
        if (fd := stream.read_fd) is None:
            return
        read_size = _PIPE_CHUNK_BYTES
        if self._post_exit:
            remaining = _PIPE_DRAIN_BYTES - stream.grace_bytes
            if remaining <= 0:
                self._detach_reader(stream)
                stream.paused_for_grace = True
                self._update_grace_done()
                return
            read_size = min(read_size, remaining)
        try:
            data = os.read(fd, read_size)
        except BlockingIOError:
            return
        except OSError:
            self._mark_eof(stream)
            return
        if not data:
            self._mark_eof(stream)
            return
        if not self._draining_for_stop:
            self._handle_chunk(stream, data)

    def _handle_chunk(self, stream: _StreamState, data: bytes) -> None:
        self._record_chunk(stream, data)
        if not self._post_exit:
            if stream.over_limit:
                self._detach_reader(stream)
                self.limit_hit.set()
            return
        stream.grace_bytes += len(data)
        if stream.grace_bytes >= _PIPE_DRAIN_BYTES:
            self._detach_reader(stream)
            stream.paused_for_grace = True
            self._update_grace_done()

    def _rearm_paused_readers(self) -> None:
        for stream in self._streams:
            if (
                not stream.eof
                and not stream.reader_registered
                and stream.read_fd is not None
            ):
                with suppress(OSError, RuntimeError):
                    self._loop.add_reader(stream.read_fd, self._on_readable, stream)
                    stream.reader_registered = True

    def enter_termination_drain(self) -> None:
        self._draining_for_stop = True
        self._rearm_paused_readers()

    def _drain_ready_nonblocking(self) -> None:
        for stream in self._streams:
            while (fd := stream.read_fd) is not None:
                remaining = _PIPE_DRAIN_BYTES - stream.grace_bytes
                if remaining <= 0:
                    break
                try:
                    data = os.read(fd, min(_PIPE_CHUNK_BYTES, remaining))
                except BlockingIOError:
                    break
                except OSError:
                    self._mark_eof(stream)
                    break
                if not data:
                    self._mark_eof(stream)
                    break
                if not self._draining_for_stop:
                    self._record_chunk(stream, data)
                stream.grace_bytes += len(data)

    async def finish_and_handoff(self, *, grace_seconds: float) -> bool:
        self._post_exit = True
        # Re-arm streams paused by live backpressure so already-EOF pipes close cleanly.
        self._rearm_paused_readers()
        self._update_grace_done()
        cancelled = False
        if grace_seconds > 0 and not self._grace_done.is_set():
            try:
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._grace_done.wait(), timeout=grace_seconds
                    )
            except asyncio.CancelledError:
                cancelled = True
        for stream in self._streams:
            self._detach_reader(stream)
        self._drain_ready_nonblocking()
        open_fds: list[int] = []
        for stream in self._streams:
            if (fd := stream.read_fd) is not None:
                stream.read_fd = None
                open_fds.append(fd)
        if not open_fds:
            self.abort_close()
            if cancelled:
                raise asyncio.CancelledError
            return False
        try:
            launch_discard_helper(open_fds)
        except BaseException as error:
            if cancelled:
                raise asyncio.CancelledError from error
            raise
        finally:
            self.abort_close()
        if cancelled:
            raise asyncio.CancelledError
        return True

    def abort_close(self) -> None:
        self.close_write_ends()
        for stream in self._streams:
            self._close_read_end(stream)


__all__ = ["PosixOutputCapture"]
