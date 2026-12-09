"""Newline-delimited JSON-RPC over one local socket connection, as on stdio,
and who is at the other end of it.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
import json
import socket
import struct
import sys
from typing import Any

from vibe.app_server.transport import (
    CONNECTION_RESYNC_METHOD,
    InvalidJsonRpcMessage,
    decode_json_rpc_message,
)
from vibe.observability.logging import logger

# A line longer than this ends the connection: the reader buffers a whole line.
MAX_LINE_BYTES = 64 * 1024 * 1024
# Notifications queued for a client that stopped reading, past which it gets
# no more until it catches up (ADR 0023).
NOTIFICATION_BACKLOG_BYTES = 8 * 1024 * 1024
# Responses and server requests queued for a client that stopped reading, past
# which its next messages are not read until it catches up. They are never
# dropped: a client that keeps asking without reading waits instead of growing
# the shared server's memory.
REPLY_BACKLOG_BYTES = 8 * 1024 * 1024
# Requests of a client being answered, past which its next requests wait, read
# but not handled, until one is answered: each one handled starts work whose
# answer will queue. Its answers to the server's own requests still go through.
MAX_UNANSWERED_REQUESTS = 1024
# How long a close waits for the client to read what was sent before it.
_CLOSE_FLUSH_S = 5.0
# The same, once the server itself ends the connection as it stops: a client
# that reads gets its last messages, and the stop does not wait on one that
# does not.
_SHUTDOWN_FLUSH_S = 1.0
# How long a close then waits for the socket to close: a client that stopped
# reading (suspended) never lets it, and the exit must not wait on one client.
_CLOSE_WAIT_S = 1.0

# macOS <sys/un.h> and <sys/ucred.h>.
_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_LOCAL_PEERPID = 0x002
_XUCRED_VERSION = 0
# struct xucred: u_int cr_version; uid_t cr_uid; short cr_ngroups;
# gid_t cr_groups[16].
_XUCRED_SIZE = 76
# Linux struct ucred: pid_t pid; uid_t uid; gid_t gid.
_UCRED = struct.Struct("=iII")


def peer_uid(sock: socket.socket) -> int:
    """The effective uid of the process at the other end of ``sock``, as the
    kernel recorded it when it connected. Raises ``OSError`` when the platform
    cannot tell.
    """
    if sys.platform == "darwin":
        raw = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED_SIZE)
        version, uid = struct.unpack_from("=II", raw)
        if version != _XUCRED_VERSION:
            raise OSError(f"Unknown xucred version {version}")
        return uid
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None:
        raise OSError("This platform cannot read a socket peer's credentials")
    _, uid, _ = _UCRED.unpack(
        sock.getsockopt(socket.SOL_SOCKET, so_peercred, _UCRED.size)
    )
    return uid


def peer_pid(sock: socket.socket) -> int | None:
    """The pid of the process that connected, for logs; None when unknown."""
    try:
        if sys.platform == "darwin":
            return sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID)
        so_peercred = getattr(socket, "SO_PEERCRED", None)
        if so_peercred is None:
            return None
        pid, _, _ = _UCRED.unpack(
            sock.getsockopt(socket.SOL_SOCKET, so_peercred, _UCRED.size)
        )
    except OSError:
        return None
    return pid


class SocketJsonRpcTransport:
    """One client's channel over a stream connection.

    Messages go out in order through a writer of their own, so no sender waits
    on a client that stops reading (suspended with Ctrl-Z, frozen). Responses
    and server requests always wait their turn. Once the notifications queued
    reach ``notification_backlog_bytes``, the client gets no more of them until
    the queue has drained; it then gets one ``connection/resync`` first, and
    the handler given to :meth:`on_resync` runs (ADR 0023). Once the responses
    and server requests queued reach ``reply_backlog_bytes``, the client's next
    messages wait unread until it has read enough of them. Once
    ``max_unanswered_requests`` of its requests are being answered, its next
    requests wait until one is, while its answers to the server's requests are
    still read; past ``reply_backlog_bytes`` of waiting requests, reading
    waits too. A client gone mid-write ends the writes quietly: its end of
    stream ends the reads.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        notification_backlog_bytes: int = NOTIFICATION_BACKLOG_BYTES,
        reply_backlog_bytes: int = REPLY_BACKLOG_BYTES,
        max_unanswered_requests: int = MAX_UNANSWERED_REQUESTS,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._closed = False
        self._peer_gone = False
        self._notification_backlog_bytes = notification_backlog_bytes
        self._reply_backlog_bytes = reply_backlog_bytes
        self._queued_reply_bytes = 0
        self._max_unanswered_requests = max_unanswered_requests
        self._unanswered: set[str | int] = set()
        # Requests read while too many were being answered, and their size.
        self._waiting_requests: deque[tuple[dict[str, Any], int]] = deque()
        self._waiting_request_bytes = 0
        # Set when something changed that may let a waiting read go on.
        self._changed = asyncio.Event()
        self._read_paused = False
        # Each line, and whether it is a notification.
        self._queue: deque[tuple[bytes, bool]] = deque()
        self._queued_notification_bytes = 0
        self._withholding = False
        self._queued = asyncio.Event()
        self._drained = asyncio.Event()
        self._drained.set()
        self._writing: asyncio.Task[None] | None = None
        self._resync_handler: Callable[[], None] | None = None
        self._close_flush_s = _CLOSE_FLUSH_S

    def flush_briefly_on_close(self) -> None:
        """The server stops: :meth:`close` waits less for the client."""
        self._close_flush_s = min(self._close_flush_s, _SHUTDOWN_FLUSH_S)

    @property
    def withholding_notifications(self) -> bool:
        return self._withholding

    def on_resync(self, handler: Callable[[], None]) -> None:
        self._resync_handler = handler

    async def send(self, message: dict[str, Any]) -> None:
        if self._closed:
            raise RuntimeError("JSON-RPC transport is closed")
        if self._peer_gone:
            return
        notification = "id" not in message
        if notification and self._withholding:
            return
        line = json.dumps(message, separators=(",", ":")).encode() + b"\n"
        if notification:
            self._queued_notification_bytes += len(line)
            if self._queued_notification_bytes >= self._notification_backlog_bytes:
                logger.warning(
                    "A shared client stopped reading: its notifications are "
                    "withheld until it catches up"
                )
                self._withholding = True
        else:
            self._queued_reply_bytes += len(line)
            if "method" not in message and isinstance(message["id"], str | int):
                self._unanswered.discard(message["id"])
                self._changed.set()
        self._queue.append((line, notification))
        self._drained.clear()
        self._queued.set()
        if self._writing is None:
            self._writing = asyncio.create_task(
                self._write_queued(), name="vibe-socket-writer"
            )

    async def _write_queued(self) -> None:
        while True:
            if not self._queue:
                if self._withholding:
                    await self._resync()
                    if self._peer_gone:
                        self._drained.set()
                        return
                    continue
                self._drained.set()
                self._queued.clear()
                await self._queued.wait()
                continue
            line, notification = self._queue.popleft()
            written = await self._write(line)
            if notification:
                self._queued_notification_bytes -= len(line)
            else:
                self._queued_reply_bytes -= len(line)
                self._changed.set()
            if not written:
                self._queue.clear()
                self._queued_notification_bytes = 0
                self._queued_reply_bytes = 0
                self._changed.set()
                self._drained.set()
                return

    async def _resync(self) -> None:
        """The client caught up: it is told to read its state again before
        any new notification reaches it.
        """
        resync = {"jsonrpc": "2.0", "method": CONNECTION_RESYNC_METHOD, "params": {}}
        if not await self._write(
            json.dumps(resync, separators=(",", ":")).encode() + b"\n"
        ):
            return
        self._withholding = False
        logger.info("A shared client caught up: notifications resume")
        if self._resync_handler is not None:
            try:
                self._resync_handler()
            except Exception:
                logger.warning("Could not handle a connection resync", exc_info=True)

    async def _write(self, line: bytes) -> bool:
        try:
            self._writer.write(line)
            await self._writer.drain()
        except ConnectionError:
            self._peer_gone = True
            return False
        return True

    def _may_read(self) -> bool:
        return (
            self._closed
            or self._peer_gone
            or (
                self._queued_reply_bytes < self._reply_backlog_bytes
                and self._waiting_request_bytes < self._reply_backlog_bytes
            )
        )

    def _may_handle_request(self) -> bool:
        # An answer frees its request's slot once queued, not once read: a
        # client that stops reading must not get more requests handled.
        return (
            len(self._unanswered) < self._max_unanswered_requests
            and self._queued_reply_bytes < self._reply_backlog_bytes
        )

    async def _until_changed(self, reading: asyncio.Future[bytes] | None) -> None:
        """Wait for a change that may let the reads go on, or for ``reading``."""
        self._changed.clear()
        changed = asyncio.ensure_future(self._changed.wait())
        try:
            await asyncio.wait(
                {changed} if reading is None else {changed, reading},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            changed.cancel()

    def _note_paused(self) -> None:
        """Warn once per pause: each answer the client reads wakes it."""
        if self._read_paused:
            return
        self._read_paused = True
        logger.warning(
            "A shared client stopped reading its responses: its next messages "
            "wait until it catches up"
        )

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        reading: asyncio.Future[bytes] | None = None
        try:
            while True:
                if self._waiting_requests and self._may_handle_request():
                    request, size = self._waiting_requests.popleft()
                    self._waiting_request_bytes -= size
                    self._unanswered.add(request["id"])
                    yield request
                    continue
                if reading is None:
                    if not self._may_read():
                        self._note_paused()
                        await self._until_changed(None)
                        continue
                    self._read_paused = False
                    reading = asyncio.ensure_future(self._reader.readline())
                if self._waiting_requests:
                    # A request waits for one of its own to be answered, which
                    # may take the client's answer to a request of the server.
                    await self._until_changed(reading)
                    if not reading.done():
                        continue
                try:
                    # Kept in ``reading`` until done, so a cancel of the
                    # reads cancels it too.
                    raw = await reading
                    reading = None
                except ConnectionError:
                    return
                except ValueError as exc:
                    # The line outgrew the reader's limit.
                    raise InvalidJsonRpcMessage("JSON-RPC message too long") from exc
                if not raw:
                    return
                if not raw.strip():
                    continue
                message = decode_json_rpc_message(raw)
                request_id = message.get("id")
                if "method" in message and isinstance(request_id, str | int):
                    if self._waiting_requests or not self._may_handle_request():
                        if not self._waiting_requests:
                            logger.warning(
                                "A shared client has too many requests being "
                                "answered: its next ones wait"
                            )
                        self._waiting_requests.append((message, len(raw)))
                        self._waiting_request_bytes += len(raw)
                        continue
                    self._unanswered.add(request_id)
                yield message
        finally:
            if reading is not None:
                reading.cancel()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Nothing waits for room any more: the reads end with the connection.
        self._changed.set()
        writing = self._writing
        flushed = True
        if writing is not None:
            # What was sent before, such as the answer to ``session/stop``,
            # still reaches a client that reads.
            try:
                await asyncio.wait_for(self._drained.wait(), self._close_flush_s)
            except TimeoutError:
                logger.warning("A shared client did not read its last messages")
                flushed = False
            writing.cancel()
            await asyncio.gather(writing, return_exceptions=True)
        if not flushed:
            # What it did not read is dropped: a graceful close would wait
            # for it forever.
            self._writer.transport.abort()
            return
        self._writer.close()
        try:
            await asyncio.wait_for(self._writer.wait_closed(), _CLOSE_WAIT_S)
        except TimeoutError:
            logger.warning("A shared client did not read its last messages")
            self._writer.transport.abort()
        except (ConnectionError, OSError):
            pass


__all__ = [
    "MAX_LINE_BYTES",
    "MAX_UNANSWERED_REQUESTS",
    "NOTIFICATION_BACKLOG_BYTES",
    "REPLY_BACKLOG_BYTES",
    "SocketJsonRpcTransport",
    "peer_pid",
    "peer_uid",
]
