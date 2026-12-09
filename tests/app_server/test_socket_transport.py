"""A shared client that stops reading still gets every response, loses its
notifications past a backlog, and is told to resync once it caught up
(ADR 0023).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import json
import logging
import socket
from typing import Any

import pytest

from vibe.app_server import _socket_transport
from vibe.app_server._socket_transport import SocketJsonRpcTransport
from vibe.app_server.transport import CONNECTION_RESYNC_METHOD


@dataclass
class _Connection:
    transport: SocketJsonRpcTransport
    client: asyncio.StreamReader
    client_writer: asyncio.StreamWriter

    async def read(self) -> dict[str, Any]:
        line = await asyncio.wait_for(self.client.readline(), 5)
        assert line, "the server ended the connection"
        return json.loads(line)


@asynccontextmanager
async def _connected(
    *,
    backlog_bytes: int,
    reply_backlog_bytes: int = _socket_transport.REPLY_BACKLOG_BYTES,
    max_unanswered_requests: int = _socket_transport.MAX_UNANSWERED_REQUESTS,
    socket_buffer_bytes: int | None = None,
) -> AsyncIterator[_Connection]:
    server_socket, client_socket = socket.socketpair()
    if socket_buffer_bytes is not None:
        # The kernel holds little of what the client does not read.
        server_socket.setsockopt(
            socket.SOL_SOCKET, socket.SO_SNDBUF, socket_buffer_bytes
        )
        client_socket.setsockopt(
            socket.SOL_SOCKET, socket.SO_RCVBUF, socket_buffer_bytes
        )
    reader, writer = await asyncio.open_connection(sock=server_socket)
    client, client_writer = await asyncio.open_connection(sock=client_socket)
    transport = SocketJsonRpcTransport(
        reader,
        writer,
        notification_backlog_bytes=backlog_bytes,
        reply_backlog_bytes=reply_backlog_bytes,
        max_unanswered_requests=max_unanswered_requests,
    )
    try:
        yield _Connection(transport, client, client_writer)
    finally:
        await transport.close()
        client_writer.close()
        with suppress(ConnectionError, OSError):
            await client_writer.wait_closed()


def _notification(index: int) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": "test/notification",
        "params": {"index": index, "padding": "x" * 40},
    }


@pytest.mark.asyncio
async def test_a_client_that_stops_reading_loses_notifications_not_responses() -> None:
    async with _connected(backlog_bytes=300) as connection:
        resyncs: list[None] = []
        resynced = asyncio.Event()

        def on_resync() -> None:
            resyncs.append(None)
            resynced.set()

        connection.transport.on_resync(on_resync)
        # No await yields to the writer: everything queues as if the client
        # were not reading.
        for index in range(10):
            await connection.transport.send(_notification(index))
        assert connection.transport.withholding_notifications
        await connection.transport.send({"jsonrpc": "2.0", "id": 1, "result": {}})
        await connection.transport.send(_notification(10))

        received: list[dict[str, Any]] = []
        while not received or received[-1].get("method") != CONNECTION_RESYNC_METHOD:
            received.append(await connection.read())

        notifications = [m["params"]["index"] for m in received[:-2]]
        assert notifications == list(range(len(notifications)))
        assert 0 < len(notifications) < 10
        assert received[-2] == {"jsonrpc": "2.0", "id": 1, "result": {}}
        await asyncio.wait_for(resynced.wait(), 5)
        assert resyncs == [None]
        assert not connection.transport.withholding_notifications

        await connection.transport.send(_notification(11))
        assert (await connection.read())["params"]["index"] == 11


@pytest.mark.asyncio
async def test_a_client_that_asks_without_reading_waits_for_room() -> None:
    # Responses are never dropped: past the reply backlog, the client's next
    # message stays unread until it reads, so the queue stops growing.
    async with _connected(
        backlog_bytes=300, reply_backlog_bytes=100_000, socket_buffer_bytes=4096
    ) as connection:
        responses = [
            {"jsonrpc": "2.0", "id": index, "result": {"padding": "x" * 30_000}}
            for index in range(10)
        ]
        for response in responses:
            await connection.transport.send(response)
        request = {"jsonrpc": "2.0", "id": 99, "method": "test/request"}
        connection.client_writer.write(json.dumps(request).encode() + b"\n")
        await connection.client_writer.drain()

        messages = connection.transport.messages()
        reading = asyncio.ensure_future(anext(messages))
        await asyncio.sleep(0.2)
        assert not reading.done()

        assert [await connection.read() for _ in responses] == responses
        assert await asyncio.wait_for(reading, 5) == request


@pytest.mark.asyncio
async def test_a_client_waits_once_too_many_of_its_requests_are_unanswered() -> None:
    # Each request read starts work whose answer will queue: a client that
    # pipelines requests faster than they are answered waits before they pile
    # up, even before any answer is queued.
    async with _connected(backlog_bytes=300, max_unanswered_requests=2) as connection:
        for index in range(3):
            request = {"jsonrpc": "2.0", "id": index, "method": "test/request"}
            connection.client_writer.write(json.dumps(request).encode() + b"\n")
        await connection.client_writer.drain()

        messages = connection.transport.messages()
        assert [(await anext(messages))["id"] for _ in range(2)] == [0, 1]
        reading = asyncio.ensure_future(anext(messages))
        await asyncio.sleep(0.2)
        assert not reading.done()

        await connection.transport.send({"jsonrpc": "2.0", "id": 0, "result": {}})
        assert (await asyncio.wait_for(reading, 5))["id"] == 2


@pytest.mark.asyncio
async def test_a_client_s_answers_to_the_server_go_through_while_its_requests_wait() -> (
    None
):
    # The request being answered may wait on the client's answer to a request
    # of the server (an approval): that answer is still read.
    async with _connected(backlog_bytes=300, max_unanswered_requests=1) as connection:
        first = {"jsonrpc": "2.0", "id": 1, "method": "test/request"}
        second = {"jsonrpc": "2.0", "id": 2, "method": "test/request"}
        answer = {"jsonrpc": "2.0", "id": "server-1", "result": {}}
        for message in (first, second, answer):
            connection.client_writer.write(json.dumps(message).encode() + b"\n")
        await connection.client_writer.drain()

        messages = connection.transport.messages()
        assert await anext(messages) == first
        assert await asyncio.wait_for(anext(messages), 5) == answer
        reading = asyncio.ensure_future(anext(messages))
        await asyncio.sleep(0.2)
        assert not reading.done()

        await connection.transport.send({"jsonrpc": "2.0", "id": 1, "result": {}})
        assert await asyncio.wait_for(reading, 5) == second


@pytest.mark.asyncio
async def test_a_waiting_request_waits_while_the_client_does_not_read_its_answers() -> (
    None
):
    # A request's slot frees once its answer is queued, not read: a client
    # that stops reading gets no more of its waiting requests handled.
    async with _connected(
        backlog_bytes=300,
        reply_backlog_bytes=100_000,
        max_unanswered_requests=1,
        socket_buffer_bytes=4096,
    ) as connection:
        for index in (1, 2):
            request = {"jsonrpc": "2.0", "id": index, "method": "test/request"}
            connection.client_writer.write(json.dumps(request).encode() + b"\n")
        await connection.client_writer.drain()
        messages = connection.transport.messages()
        assert (await anext(messages))["id"] == 1
        reading = asyncio.ensure_future(anext(messages))
        await asyncio.sleep(0.1)
        assert not reading.done()

        unread = [
            {"jsonrpc": "2.0", "id": f"x{index}", "result": {"padding": "x" * 30_000}}
            for index in range(10)
        ]
        answer = {"jsonrpc": "2.0", "id": 1, "result": {}}
        for message in [*unread, answer]:
            await connection.transport.send(message)
        await asyncio.sleep(0.2)
        assert not reading.done()

        assert [await connection.read() for _ in range(11)] == [*unread, answer]
        assert (await asyncio.wait_for(reading, 5))["id"] == 2


@pytest.mark.asyncio
async def test_a_cancelled_read_leaves_the_next_line_to_the_next_reader() -> None:
    async with _connected(backlog_bytes=300) as connection:
        reading = asyncio.ensure_future(anext(connection.transport.messages()))
        await asyncio.sleep(0.1)
        reading.cancel()
        with suppress(asyncio.CancelledError):
            await reading
        request = {"jsonrpc": "2.0", "id": 1, "method": "test/request"}
        connection.client_writer.write(json.dumps(request).encode() + b"\n")
        await connection.client_writer.drain()

        messages = connection.transport.messages()
        assert await asyncio.wait_for(anext(messages), 5) == request


async def _paused_on_answers(connection: _Connection) -> asyncio.Future[Any]:
    for index in range(10):
        await connection.transport.send({
            "jsonrpc": "2.0",
            "id": index,
            "result": {"padding": "x" * 30_000},
        })
    reading = asyncio.ensure_future(anext(connection.transport.messages(), None))
    await asyncio.sleep(0.2)
    assert not reading.done()
    return reading


@pytest.mark.asyncio
async def test_a_paused_read_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    # Each answer the client reads wakes the paused read: it still warns once.
    async with _connected(
        backlog_bytes=300, reply_backlog_bytes=100_000, socket_buffer_bytes=4096
    ) as connection:
        with caplog.at_level(logging.WARNING, logger=_socket_transport.logger.name):
            reading = await _paused_on_answers(connection)
            for _ in range(3):
                await connection.read()
            await asyncio.sleep(0.1)
            assert not reading.done()
            reading.cancel()

        warnings = [
            record
            for record in caplog.records
            if "stopped reading its responses" in record.getMessage()
        ]
        assert len(warnings) == 1


@pytest.mark.asyncio
async def test_losing_the_client_ends_a_paused_read() -> None:
    async with _connected(
        backlog_bytes=300, reply_backlog_bytes=100_000, socket_buffer_bytes=4096
    ) as connection:
        reading = await _paused_on_answers(connection)
        connection.client_writer.close()

        assert await asyncio.wait_for(reading, 5) is None


@pytest.mark.asyncio
async def test_closing_ends_a_paused_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_socket_transport, "_CLOSE_FLUSH_S", 0.2)
    async with _connected(
        backlog_bytes=300, reply_backlog_bytes=100_000, socket_buffer_bytes=4096
    ) as connection:
        reading = await _paused_on_answers(connection)
        await connection.transport.close()

        assert await asyncio.wait_for(reading, 5) is None


@pytest.mark.asyncio
async def test_a_client_that_keeps_reading_never_resyncs() -> None:
    async with _connected(backlog_bytes=300) as connection:
        connection.transport.on_resync(lambda: pytest.fail("resync sent"))
        for index in range(20):
            await connection.transport.send(_notification(index))
            assert (await connection.read())["params"]["index"] == index
        assert not connection.transport.withholding_notifications


@pytest.mark.asyncio
async def test_closing_flushes_what_was_sent_before() -> None:
    async with _connected(backlog_bytes=300) as connection:
        await connection.transport.send({"jsonrpc": "2.0", "id": 7, "result": {}})
        await connection.transport.close()

        assert await connection.read() == {"jsonrpc": "2.0", "id": 7, "result": {}}
        assert await asyncio.wait_for(connection.client.readline(), 5) == b""


@pytest.mark.asyncio
async def test_a_client_gone_mid_write_does_not_hold_the_close() -> None:
    async with _connected(backlog_bytes=300) as connection:
        connection.client_writer.close()
        with suppress(ConnectionError, OSError):
            await connection.client_writer.wait_closed()
        for index in range(50):
            await connection.transport.send(_notification(index))
            await asyncio.sleep(0)

        await asyncio.wait_for(connection.transport.close(), 2)


@pytest.mark.asyncio
async def test_a_client_that_never_reads_does_not_hold_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A suspended client (Ctrl-Z): responses are never withheld, so they fill
    # the socket and the loop's buffer.
    monkeypatch.setattr(_socket_transport, "_CLOSE_FLUSH_S", 0.3)
    async with _connected(backlog_bytes=300) as connection:
        for index in range(400):
            await connection.transport.send({
                "jsonrpc": "2.0",
                "id": index,
                "result": {"padding": "x" * 50_000},
            })
        await asyncio.sleep(0.1)

        await asyncio.wait_for(connection.transport.close(), 3)


@pytest.mark.asyncio
async def test_a_server_that_stops_waits_briefly_for_a_client_that_never_reads() -> (
    None
):
    async with _connected(backlog_bytes=300) as connection:
        for index in range(400):
            await connection.transport.send({
                "jsonrpc": "2.0",
                "id": index,
                "result": {"padding": "x" * 50_000},
            })
        connection.transport.flush_briefly_on_close()

        # Well under the 5 s a client's own close waits.
        await asyncio.wait_for(connection.transport.close(), 3)
