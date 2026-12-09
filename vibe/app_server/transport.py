from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
import sys
from typing import Any, Protocol, runtime_checkable


class InvalidJsonRpcMessage(RuntimeError):
    pass


class JsonRpcTransport(Protocol):
    async def send(self, message: dict[str, Any]) -> None: ...

    def messages(self) -> AsyncIterator[dict[str, Any]]: ...

    async def close(self) -> None: ...


@runtime_checkable
class ClientLossAwareTransport(Protocol):
    """A transport that can end while its client is still there."""

    client_lost: bool


# Sent to a client that missed notifications while it was not reading, once
# it caught up: it reads again what it shows (ADR 0023).
CONNECTION_RESYNC_METHOD = "connection/resync"


@runtime_checkable
class ResyncingTransport(Protocol):
    """A transport that withholds notifications from a client that stops
    reading, and sends ``connection/resync`` once it caught up.
    """

    def on_resync(self, handler: Callable[[], None]) -> None:
        """Call ``handler`` right after each ``connection/resync`` is sent."""
        ...


class BinaryLineReader(Protocol):
    def readline(self, /) -> bytes: ...


class BinaryLineWriter(Protocol):
    def write(self, data: bytes, /) -> int: ...

    def flush(self, /) -> None: ...


_PRESSURE_SENDER_THRESHOLD = 32
_PRESSURE_WARNING_DELAY_SECONDS = 1.0


class StdioJsonRpcTransport:
    def __init__(
        self,
        reader: BinaryLineReader,
        writer: BinaryLineWriter,
        *,
        outbox_size: int = 256,
    ) -> None:
        if outbox_size < 1:
            raise ValueError("outbox_size must be positive")
        self._reader = reader
        self._writer = writer
        self._outbox: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=outbox_size)
        self._writer_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._closed = False
        self._send_lock = asyncio.Lock()
        self._pending_senders = 0
        self._high_water_senders = 0
        self._max_encoded_line_bytes = 0
        self._pressure_report: asyncio.TimerHandle | None = None
        self._pressure_reported = False

    @classmethod
    def from_standard_streams(cls) -> StdioJsonRpcTransport:
        return cls(sys.stdin.buffer, sys.stdout.buffer)

    async def send(self, message: dict[str, Any]) -> None:
        if self._closed:
            raise RuntimeError("JSON-RPC transport is closed")
        writer_task = self._ensure_writer()
        if not self._pending_senders and not self._outbox.full():
            self._outbox.put_nowait(self._encode(message))
            return
        self._pending_senders += 1
        self._high_water_senders = max(self._high_water_senders, self._pending_senders)
        if (
            self._pending_senders >= _PRESSURE_SENDER_THRESHOLD
            and self._pressure_report is None
            and not self._pressure_reported
        ):
            self._pressure_report = asyncio.get_running_loop().call_later(
                _PRESSURE_WARNING_DELAY_SECONDS, self._report_pressure
            )
        try:
            # One sender may encode outside the bounded outbox; lock waiters retain
            # their original message, not another encoded copy of it.
            async with self._send_lock:
                if self._closed:
                    raise RuntimeError("JSON-RPC transport is closed")
                line = self._encode(message)
                await self._enqueue(line, writer_task)
        finally:
            self._pending_senders -= 1
            if self._pending_senders < _PRESSURE_SENDER_THRESHOLD:
                self._cancel_pressure_report()

    def _encode(self, message: dict[str, Any]) -> bytes:
        line = json.dumps(message, separators=(",", ":")).encode() + b"\n"
        self._max_encoded_line_bytes = max(self._max_encoded_line_bytes, len(line))
        return line

    def _cancel_pressure_report(self) -> None:
        if self._pressure_report is not None:
            self._pressure_report.cancel()
            self._pressure_report = None

    def _report_pressure(self) -> None:
        self._pressure_report = None
        self._pressure_reported = True
        from vibe.observability.logging import logger

        logger.warning(
            "App-server output backpressure pending_senders=%d high_water_senders=%d max_encoded_line_bytes=%d outbox_capacity=%d",
            self._pending_senders,
            self._high_water_senders,
            self._max_encoded_line_bytes,
            self._outbox.maxsize,
        )

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        while raw := await asyncio.to_thread(self._reader.readline):
            yield decode_json_rpc_message(raw)

    async def close(self) -> None:
        if self._close_task is None:
            self._closed = True
            self._cancel_pressure_report()
            self._close_task = asyncio.create_task(self._finish_close())
        await asyncio.shield(self._close_task)

    def _ensure_writer(self) -> asyncio.Task[None]:
        if self._writer_task is None:
            self._writer_task = asyncio.create_task(self._write_messages())
        self._check_writer(self._writer_task)
        return self._writer_task

    async def _finish_close(self) -> None:
        writer_task = self._writer_task
        if writer_task is None:
            return
        await self._enqueue(None, writer_task, allow_writer_exit=True)
        await asyncio.shield(writer_task)

    async def _enqueue(
        self,
        item: bytes | None,
        writer_task: asyncio.Task[None],
        *,
        allow_writer_exit: bool = False,
    ) -> None:
        self._check_writer(writer_task, allow_stopped=allow_writer_exit)
        try:
            self._outbox.put_nowait(item)
            return
        except asyncio.QueueFull:
            pass
        put_task = asyncio.create_task(self._outbox.put(item))
        try:
            done, _ = await asyncio.wait(
                (put_task, writer_task), return_when=asyncio.FIRST_COMPLETED
            )
            if writer_task in done:
                self._check_writer(writer_task, allow_stopped=allow_writer_exit)
            await put_task
            self._check_writer(writer_task, allow_stopped=allow_writer_exit)
        finally:
            if not put_task.done():
                put_task.cancel()
                try:
                    await put_task
                except asyncio.CancelledError:
                    pass

    @staticmethod
    def _check_writer(
        writer_task: asyncio.Task[None], *, allow_stopped: bool = False
    ) -> None:
        if not writer_task.done():
            return
        try:
            writer_task.result()
        except asyncio.CancelledError as exc:
            raise RuntimeError("JSON-RPC writer was cancelled") from exc
        if not allow_stopped:
            raise RuntimeError("JSON-RPC writer stopped unexpectedly")

    async def _write_messages(self) -> None:
        while True:
            # One write per burst keeps a thread hop per streamed event off the loop.
            batch = [await self._outbox.get()]
            while batch[-1] is not None and not self._outbox.empty():
                batch.append(self._outbox.get_nowait())
            lines = b"".join(line for line in batch if line is not None)
            ended = batch[-1] is None
            # Neither the burst nor its joined bytes (the same object for a lone message) may
            # outlive the write: a large response would stay in memory while the next one is awaited.
            del batch
            if lines and not await asyncio.to_thread(self._write, lines):
                return
            del lines
            if ended:
                return

    def _write(self, lines: bytes) -> bool:
        try:
            self._writer.write(lines)
            self._writer.flush()
        except (BrokenPipeError, ConnectionResetError):
            # The peer went away (e.g. client hit Ctrl-C). Stop the writer
            # cleanly so shutdown can complete instead of surfacing the error.
            return False
        return True


class MemoryJsonRpcTransport:
    def __init__(
        self, incoming: asyncio.Queue[str | None], outgoing: asyncio.Queue[str | None]
    ) -> None:
        self._incoming = incoming
        self._outgoing = outgoing
        self._closed = False

    async def send(self, message: dict[str, Any]) -> None:
        if self._closed:
            raise RuntimeError("JSON-RPC transport is closed")
        await self._outgoing.put(json.dumps(message, separators=(",", ":")))

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        while (raw := await self._incoming.get()) is not None:
            yield decode_json_rpc_message(raw)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._outgoing.put(None)


def memory_transport_pair() -> tuple[MemoryJsonRpcTransport, MemoryJsonRpcTransport]:
    client_incoming: asyncio.Queue[str | None] = asyncio.Queue(maxsize=256)
    server_incoming: asyncio.Queue[str | None] = asyncio.Queue(maxsize=256)
    return (
        MemoryJsonRpcTransport(client_incoming, server_incoming),
        MemoryJsonRpcTransport(server_incoming, client_incoming),
    )


def decode_json_rpc_message(raw: str | bytes) -> dict[str, Any]:
    """One framed line as a JSON-RPC message object."""
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidJsonRpcMessage("Malformed JSON-RPC message") from exc
    if not isinstance(value, dict):
        raise InvalidJsonRpcMessage("JSON-RPC messages must be objects")
    return value
