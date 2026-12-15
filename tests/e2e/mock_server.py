from __future__ import annotations

from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import selectors
import socket
import ssl
import threading
import time
from typing import Any, TypedDict, cast

from tests.constants import CHAT_COMPLETIONS_PATH


class _DrainingThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that drains queued and in-flight requests on stop."""

    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
    ) -> None:
        self._in_flight_condition = threading.Condition()
        self._in_flight_handlers = 0
        super().__init__(server_address, handler_class)

    def process_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: Any
    ) -> None:
        with self._in_flight_condition:
            self._in_flight_handlers += 1
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self._in_flight_condition:
                self._in_flight_handlers -= 1
                self._in_flight_condition.notify_all()
            raise

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: Any
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._in_flight_condition:
                self._in_flight_handlers -= 1
                self._in_flight_condition.notify_all()

    @property
    def active_handler_count(self) -> int:
        with self._in_flight_condition:
            return self._in_flight_handlers

    def drain_queued_connections(self, *, deadline: float) -> None:
        """Accept and dispatch connections already queued in the listen backlog."""
        if self.fileno() < 0:
            return
        previous_timeout = self.timeout
        self.timeout = 0.0
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self, selectors.EVENT_READ)
                while time.monotonic() < deadline and selector.select(timeout=0):
                    self.handle_request()
        finally:
            self.timeout = previous_timeout

    def wait_for_handlers(self, *, deadline: float) -> bool:
        with self._in_flight_condition:
            while self._in_flight_handlers > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._in_flight_condition.wait(timeout=remaining)
            return True


class StreamOptionsPayload(TypedDict, total=False):
    include_usage: bool
    stream_tool_calls: bool


class ChatMessagePayload(TypedDict, total=False):
    role: str
    content: str


class ChatCompletionsRequestPayload(TypedDict, total=False):
    model: str
    messages: list[ChatMessagePayload]
    stream: bool
    stream_options: StreamOptionsPayload


type StreamChunk = dict[str, object]
type ChunkFactory = Callable[[int, ChatCompletionsRequestPayload], list[StreamChunk]]
# The HTTP status for a request; anything but 200 is sent as a JSON error body.
type StatusFactory = Callable[[int, ChatCompletionsRequestPayload], int]
# The `message` of that error body, as the provider would word it.
type ErrorMessageFactory = Callable[[int, ChatCompletionsRequestPayload], str]


class StreamingMockServer:
    @staticmethod
    def build_chunk(
        *,
        created: int,
        delta: dict[str, object],
        finish_reason: str | None,
        usage: dict[str, int] | None = None,
    ) -> StreamChunk:
        chunk: dict[str, object] = {
            "id": "mock-id",
            "object": "chat.completion.chunk",
            "created": created,
            "model": "mock-model",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if usage is not None:
            chunk["usage"] = usage
        return chunk

    @staticmethod
    def build_tool_call_delta(
        *, call_id: str, tool_name: str, arguments: str, index: int = 0
    ) -> dict[str, object]:
        return {
            "role": "assistant",
            "tool_calls": [
                {
                    "index": index,
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": arguments},
                }
            ],
        }

    @staticmethod
    def _stream_chunks() -> list[StreamChunk]:
        return [
            StreamingMockServer.build_chunk(
                created=123,
                delta={"role": "assistant", "content": "Hello"},
                finish_reason=None,
            ),
            StreamingMockServer.build_chunk(
                created=124, delta={"content": " from mock server"}, finish_reason=None
            ),
            StreamingMockServer.build_chunk(
                created=125,
                delta={},
                finish_reason="stop",
                usage={"prompt_tokens": 3, "completion_tokens": 4},
            ),
        ]

    @staticmethod
    def _merge_tool_call_delta(
        tool_calls_by_index: dict[int, dict[str, object]],
        delta_tool_call: object,
        *,
        fallback_index: int | None,
    ) -> int | None:
        if not isinstance(delta_tool_call, dict):
            return fallback_index

        index = delta_tool_call.get("index")
        if not isinstance(index, int):
            index = fallback_index
        if index is None:
            index = len(tool_calls_by_index)

        tool_call = tool_calls_by_index.setdefault(index, {"index": index})
        for key in ("id", "type"):
            if value := delta_tool_call.get(key):
                tool_call[key] = value

        function_delta = delta_tool_call.get("function")
        if not isinstance(function_delta, dict):
            return index

        function = tool_call.setdefault("function", {})
        if not isinstance(function, dict):
            function = {}
            tool_call["function"] = function

        if name := function_delta.get("name"):
            function["name"] = name
        if arguments := function_delta.get("arguments"):
            function["arguments"] = f"{function.get('arguments', '')}{arguments}"
        return index

    @staticmethod
    def _completion_response_from_chunks(
        chunks: list[StreamChunk],
    ) -> dict[str, object]:
        content_parts: list[str] = []
        tool_calls_by_index: dict[int, dict[str, object]] = {}
        active_tool_call_index: int | None = None
        finish_reason: object = "stop"
        usage: object = {"prompt_tokens": 3, "completion_tokens": 4}
        created = 123

        for chunk in chunks:
            chunk_created = chunk.get("created")
            if isinstance(chunk_created, int):
                created = chunk_created
            if chunk_usage := chunk.get("usage"):
                usage = chunk_usage
            choices = chunk.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason") is not None:
                finish_reason = choice.get("finish_reason")
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            if content := delta.get("content"):
                content_parts.append(str(content))
            if delta_tool_calls := delta.get("tool_calls"):
                if isinstance(delta_tool_calls, list):
                    for delta_tool_call in delta_tool_calls:
                        active_tool_call_index = (
                            StreamingMockServer._merge_tool_call_delta(
                                tool_calls_by_index,
                                delta_tool_call,
                                fallback_index=active_tool_call_index,
                            )
                        )

        message: dict[str, object] = {
            "role": "assistant",
            "content": "".join(content_parts),
        }
        tool_calls = [
            tool_calls_by_index[index] for index in sorted(tool_calls_by_index)
        ]
        if tool_calls:
            message["tool_calls"] = tool_calls

        return {
            "id": "mock-id",
            "object": "chat.completion",
            "created": created,
            "model": "mock-model",
            "choices": [
                {"index": 0, "message": message, "finish_reason": finish_reason}
            ],
            "usage": usage,
        }

    def __init__(
        self,
        *,
        chunk_factory: ChunkFactory | None = None,
        status_factory: StatusFactory | None = None,
        error_message_factory: ErrorMessageFactory | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.requests: list[ChatCompletionsRequestPayload] = []
        # Counted on entering do_POST for chat completions, before body read/parse,
        # so truncated or aborted POSTs are still observable after stop().
        self.received_request_count: int = 0
        # Each request's Authorization header, in the order of ``requests``.
        self.authorizations: list[str | None] = []
        self._lock = threading.Lock()
        self._chunk_factory = chunk_factory
        self._status_factory = status_factory
        self._error_message_factory = error_message_factory
        self._server = _DrainingThreadingHTTPServer(
            ("127.0.0.1", 0), self._build_handler()
        )
        self._scheme = "https" if ssl_context is not None else "http"
        if ssl_context is not None:
            self._server.socket = ssl_context.wrap_socket(
                self._server.socket, server_side=True
            )
        # The default 0.5s poll makes every `stop()` wait up to that long.
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self) -> None:
                if self.path != CHAT_COMPLETIONS_PATH:
                    self.send_response(404)
                    self.end_headers()
                    return

                with parent._lock:
                    parent.received_request_count += 1

                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                payload = cast(
                    ChatCompletionsRequestPayload, json.loads(body.decode("utf-8"))
                )

                with parent._lock:
                    parent.requests.append(payload)
                    parent.authorizations.append(self.headers.get("Authorization"))
                    request_index = len(parent.requests) - 1

                status = (
                    parent._status_factory(request_index, payload)
                    if parent._status_factory is not None
                    else 200
                )
                if status != 200:
                    message = (
                        parent._error_message_factory(request_index, payload)
                        if parent._error_message_factory is not None
                        else f"mock status {status}"
                    )
                    error_body = json.dumps({
                        "object": "error",
                        "message": message,
                        "type": "mock_error",
                    }).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(error_body)))
                    self.end_headers()
                    self.wfile.write(error_body)
                    self.wfile.flush()
                    return

                chunks = (
                    parent._chunk_factory(request_index, payload)
                    if parent._chunk_factory is not None
                    else parent._stream_chunks()
                )

                if not payload.get("stream"):
                    response = parent._completion_response_from_chunks(chunks)
                    response_body = json.dumps(response, ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(response_body)))
                    self.end_headers()
                    self.wfile.write(response_body)
                    self.wfile.flush()
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()

                for chunk in chunks:
                    data = json.dumps(chunk, ensure_ascii=False)
                    self.wfile.write(f"data: {data}\n\n".encode())
                    self.wfile.flush()
                    time.sleep(0.03)

                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        return Handler

    @property
    def api_base(self) -> str:
        return f"{self._scheme}://127.0.0.1:{self._server.server_port}/v1"

    @property
    def active_handler_count(self) -> int:
        return self._server.active_handler_count

    def start(self) -> None:
        self._thread.start()

    def stop(self, *, drain: bool = False, handler_timeout: float = 5.0) -> None:
        self._server.shutdown()
        self._thread.join(timeout=1)
        if not drain:
            self._server.server_close()
            return
        if self._scheme != "http":
            self._server.server_close()
            raise ValueError("Draining stop() is only supported for HTTP servers")
        deadline = time.monotonic() + handler_timeout
        try:
            self._server.drain_queued_connections(deadline=deadline)
        finally:
            self._server.server_close()
        self._server.wait_for_handlers(deadline=deadline)
