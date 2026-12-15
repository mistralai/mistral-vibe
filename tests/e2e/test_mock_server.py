from __future__ import annotations

import json
import selectors
import socket
import ssl
import threading
from urllib.parse import urlparse

import httpx2
import pytest

from tests.e2e.common import poll_until
from tests.e2e.mock_server import (
    ChatCompletionsRequestPayload,
    StreamingMockServer,
    _DrainingThreadingHTTPServer,
)


def _split_tool_call_factory(
    _request_index: int, _payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    return [
        StreamingMockServer.build_chunk(
            created=10,
            delta={
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_split",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"echo'},
                    }
                ],
            },
            finish_reason=None,
        ),
        StreamingMockServer.build_chunk(
            created=11,
            delta={"tool_calls": [{"function": {"arguments": ' ok"}'}}]},
            finish_reason=None,
        ),
        StreamingMockServer.build_chunk(
            created=12,
            delta={},
            finish_reason="tool_calls",
            usage={"prompt_tokens": 7, "completion_tokens": 8},
        ),
    ]


def test_non_streaming_completion_merges_split_tool_call_deltas() -> None:
    server = StreamingMockServer(chunk_factory=_split_tool_call_factory)
    server.start()
    try:
        response = httpx2.post(
            f"{server.api_base}/chat/completions",
            json={"model": "mock-model", "messages": [], "stream": False},
            timeout=5,
        )
    finally:
        server.stop()

    response.raise_for_status()
    response_json = response.json()
    choices = response_json["choices"]
    assert isinstance(choices, list)
    choice = choices[0]
    assert isinstance(choice, dict)
    message = choice["message"]
    assert isinstance(message, dict)
    tool_calls = message["tool_calls"]
    assert isinstance(tool_calls, list)
    assert tool_calls == [
        {
            "index": 0,
            "id": "call_split",
            "type": "function",
            "function": {"name": "bash", "arguments": '{"command":"echo ok"}'},
        }
    ]
    assert choice["finish_reason"] == "tool_calls"
    assert response_json["usage"] == {"prompt_tokens": 7, "completion_tokens": 8}
    assert server.requests == [{"model": "mock-model", "messages": [], "stream": False}]


def _server_port(server: StreamingMockServer) -> int:
    port = urlparse(server.api_base).port
    assert port is not None
    return port


def _listener_closed(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.1):
            return False
    except OSError:
        return True


def test_stop_drains_in_flight_request_before_returning() -> None:
    server = StreamingMockServer()
    server.start()
    port = _server_port(server)
    body = json.dumps({"model": "mock-model", "messages": [], "stream": False}).encode()
    headers = (
        f"POST /v1/chat/completions HTTP/1.0\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"\r\n"
    ).encode()

    stop_thread = threading.Thread(target=server.stop, kwargs={"drain": True})
    stop_started = False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.sendall(headers)
            poll_until(
                lambda: server.received_request_count == 1,
                timeout=5,
                message="Timed out waiting for mock server to accept chat-completions POST",
            )
            assert server.requests == []

            stop_thread.start()
            stop_started = True
            poll_until(
                lambda: _listener_closed(port),
                timeout=5,
                message="Timed out waiting for mock server listener to close",
            )
            assert stop_thread.is_alive()

            conn.sendall(body)
            conn.shutdown(socket.SHUT_WR)
            while conn.recv(4096):
                pass
    finally:
        if stop_started:
            stop_thread.join(timeout=5)
        else:
            server.stop(drain=True)

    assert not stop_thread.is_alive()
    assert server.active_handler_count == 0
    assert server.received_request_count == 1
    assert server.requests == [{"model": "mock-model", "messages": [], "stream": False}]


def test_received_request_count_tracks_aborted_post_before_body_parse() -> None:
    server = StreamingMockServer()
    server.start()
    port = _server_port(server)
    truncated_request = (
        f"POST /v1/chat/completions HTTP/1.0\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Content-Length: 64\r\n"
        f"\r\n"
        f'{{"model":'
    ).encode()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.sendall(truncated_request)
        poll_until(
            lambda: server.received_request_count == 1,
            timeout=5,
            message="Timed out waiting for mock server to register truncated POST",
        )
    finally:
        server.stop(drain=True)

    assert server.active_handler_count == 0
    assert server.received_request_count == 1
    assert server.requests == []


def _start_paused_server(
    monkeypatch: pytest.MonkeyPatch, *, ssl_context: ssl.SSLContext | None = None
) -> tuple[StreamingMockServer, threading.Event]:
    started = threading.Event()
    shutdown_called = threading.Event()

    def paused_serve_forever(
        _self: _DrainingThreadingHTTPServer, poll_interval: float = 0.05
    ) -> None:
        del poll_interval
        started.set()
        shutdown_called.wait(timeout=5)

    def trigger_shutdown(_self: _DrainingThreadingHTTPServer) -> None:
        shutdown_called.set()

    monkeypatch.setattr(
        _DrainingThreadingHTTPServer, "serve_forever", paused_serve_forever
    )
    monkeypatch.setattr(_DrainingThreadingHTTPServer, "shutdown", trigger_shutdown)
    server = StreamingMockServer(ssl_context=ssl_context)
    server.start()
    return server, started


def test_stop_drains_queued_post_from_accept_backlog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, started = _start_paused_server(monkeypatch)
    try:
        assert started.wait(timeout=5)
        port = _server_port(server)
        payload = {"model": "mock-model", "messages": [], "stream": False}
        body = json.dumps(payload).encode()
        request_bytes = (
            f"POST /v1/chat/completions HTTP/1.0\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"\r\n"
        ).encode() + body

        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.sendall(request_bytes)

        with selectors.DefaultSelector() as selector:
            selector.register(server._server, selectors.EVENT_READ)
            ready = selector.select(timeout=1.0)
        assert ready, "Expected queued connection to sit in the listen backlog"
        assert server.received_request_count == 0
        assert server.requests == []
    finally:
        server.stop(drain=True)

    assert server.active_handler_count == 0
    assert server.received_request_count == 1
    assert server.requests == [{"model": "mock-model", "messages": [], "stream": False}]


def test_stop_respects_handler_timeout_for_stalled_request() -> None:
    server = StreamingMockServer()
    server.start()
    try:
        port = _server_port(server)
        stalled_headers = (
            f"POST /v1/chat/completions HTTP/1.0\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Length: 64\r\n"
            f"\r\n"
        ).encode()

        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.sendall(stalled_headers)
            poll_until(
                lambda: server.received_request_count == 1,
                timeout=5,
                message="Timed out waiting for mock server to accept stalled POST",
            )
            server.stop(drain=True, handler_timeout=0.05)
            assert _listener_closed(port)
            assert server.active_handler_count == 1

        poll_until(
            lambda: server.active_handler_count == 0,
            timeout=5,
            message="Timed out waiting for stalled handler to exit after client closed",
        )
        assert server.received_request_count == 1
        assert server.requests == []
    finally:
        server.stop()


def test_tls_stop_preserves_non_draining_path_and_rejects_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, started = _start_paused_server(
        monkeypatch, ssl_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    )
    try:
        assert started.wait(timeout=5)
        port = _server_port(server)
        # A raw TCP connection with no TLS ClientHello would block SSLSocket.accept().
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            server.stop()
            assert _listener_closed(port)
    finally:
        server.stop()

    drain_server, drain_started = _start_paused_server(
        monkeypatch, ssl_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    )
    try:
        assert drain_started.wait(timeout=5)
        drain_port = _server_port(drain_server)
        with socket.create_connection(("127.0.0.1", drain_port), timeout=5):
            with pytest.raises(ValueError, match="HTTP"):
                drain_server.stop(drain=True, handler_timeout=0.05)
            assert _listener_closed(drain_port)
    finally:
        drain_server.stop()
