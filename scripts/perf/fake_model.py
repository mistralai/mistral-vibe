"""A scripted, OpenAI-compatible fake model for the bench.

    python -m scripts.perf.fake_model --port P --log model.jsonl [--seed S] [--speed X]

Serves ``POST /v1/chat/completions`` (streamed as SSE or not) and ``GET /v1/models`` on
127.0.0.1. For a chat request it takes the turn's user message (the last one, tag-wrapped notes
``<...>`` skipped) and its ``PERF:<role>:<sid8>:<turn>`` marker (see ``workload``), counts the
assistant tool-call messages after it (the round) and plays that round of the role's plan: streamed reasoning then text, then one tool call, or the final
answer once the plan is done. A turn resumed after a restart therefore carries on where it stopped.
A turn without a marker (a scheduled loop's prompt) plays the ``loop`` plan when the request
offers tools, else (a title, a compaction) a short answer. Tool names come from the request's ``tools`` list.

Latency, lengths and pacing come from a RNG seeded with (seed, marker, round), so runs compare.
``speed`` divides every delay (store generation runs fast). The work pass sends two acknowledged
chunks per text kind rather than pacing individual words. Text carries stamps
``PERFTS{<unix time>}`` every 20 words so a driver can measure stream delivery latency.

Log, one JSON object per line, each with ``kind`` and ``t`` (unix time):

- ``listening``: ``port``, ``seed``;
- ``request``: ``id`` (per process), ``role`` and ``marker`` (null when unmarked), ``round``,
  ``stream``, ``n_messages``, ``n_tools``, ``bytes`` (request body);
- ``first_byte``: ``id``, when the first SSE chunk is sent;
- ``tool_call``: ``id``, ``role``, ``marker``, ``round``, ``tool``;
- ``done``: ``id``, ``role``, ``marker``, ``round``, ``finish`` (``stop``/``tool_calls``),
  ``took_s``;
- ``error``: ``error``.

"Send to first model request" is a ``request`` with ``round`` 0 for a marker; "tool turnaround" is
a ``tool_call``'s ``done`` to the next ``request`` of the same marker.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
import errno
import hashlib
import json
from pathlib import Path
import random
import time
from typing import Any, TextIO

from scripts.perf.workload import marker as make_marker, parse_marker, plan

JsonObject = dict[str, Any]
TextAck = Callable[[str, str, bool], AbstractAsyncContextManager[None]]
TextAckFor = Callable[[str | None, bool], TextAck | None]

WORDS = (
    "the session reads the repository and runs a few commands while other sessions "
    "stream their answers back so the app server stays busy with real work"
).split()
STAMP_EVERY = 20
PARAGRAPH_WORDS = 50
REASONING_SHARE = 0.3
SHORT_ANSWER = "Done."


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return ""


def _rounds_after(messages: list[JsonObject], index: int) -> int:
    return sum(
        1
        for message in messages[index + 1 :]
        if message.get("role") == "assistant" and message.get("tool_calls")
    )


def turn_state(body: JsonObject) -> tuple[str | None, str, int, str | None, int]:
    """(role, sid8, turn, marker, round) of the turn's user message; role None when unmarked.

    The turn's user message is the last user message that is not a tag-wrapped note the server
    adds (``<...>``): a scheduled loop's prompt comes after the previous turn's marked message.
    """
    messages = body.get("messages") or []
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") != "user":
            continue
        text = _text(messages[index].get("content"))
        found = parse_marker(text)
        if found is not None:
            role, sid8, turn = found
            return (
                role,
                sid8,
                turn,
                make_marker(role, sid8, turn),
                _rounds_after(messages, index),
            )
        if not text.lstrip().startswith("<"):
            return None, "00000000", 0, None, _rounds_after(messages, index)
    return None, "00000000", 0, None, _rounds_after(messages, -1)


class FakeModel:
    def __init__(
        self,
        log: TextIO,
        seed: int,
        speed: float = 1.0,
        *,
        text_ack_for: TextAckFor | None = None,
    ) -> None:
        self.log_file = log
        self.seed = seed
        self.speed = speed
        self.text_ack_for = text_ack_for
        self.sequence = 0

    def log(self, **record: Any) -> None:
        record["t"] = round(time.time(), 4)
        self.log_file.write(json.dumps(record) + "\n")
        self.log_file.flush()

    def rng(self, marker: str, round_: int) -> random.Random:
        digest = hashlib.sha256(f"{self.seed}|{marker}|{round_}".encode()).digest()
        return random.Random(int.from_bytes(digest[:8], "big"))

    async def sleep(self, seconds: float) -> None:
        if seconds > 0:
            await asyncio.sleep(seconds / self.speed)

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                request = await _read_request(reader)
                if request is None:
                    break
                method, path, raw = request
                path = path.split("?", 1)[0].rstrip("/")
                if method == "POST" and path.endswith("/chat/completions"):
                    try:
                        body = json.loads(raw or b"{}")
                    except ValueError:
                        body = {}
                    self.sequence += 1
                    await self.complete(writer, self.sequence, body)
                elif method == "GET" and path.endswith("/models"):
                    await _send_json(
                        writer,
                        "200 OK",
                        {
                            "object": "list",
                            "data": [
                                {
                                    "id": "perf-model",
                                    "object": "model",
                                    "owned_by": "perf",
                                }
                            ],
                        },
                    )
                else:
                    await _send_json(
                        writer,
                        "404 Not Found",
                        {"error": {"message": "fake model: not found"}},
                    )
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            self.log(kind="error", error=repr(exc))
        finally:
            writer.close()

    async def complete(
        self, writer: asyncio.StreamWriter, request_id: int, body: JsonObject
    ) -> None:
        role, sid8, turn, marker, round_ = turn_state(body)
        messages = body.get("messages") or []
        tools: dict[str, JsonObject] = {}
        for tool in body.get("tools") or []:
            function = tool.get("function") or {}
            if function.get("name"):
                tools[function["name"]] = function.get("parameters") or {}
        request = _Request(
            id=request_id,
            role=role,
            marker=marker,
            round=round_,
            rng=self.rng(marker or f"unmarked-{len(messages)}", round_),
            has_tools=bool(tools),
            event=_Events(
                f"chatcmpl-perf-{request_id}",
                int(time.time()),
                body.get("model") or "perf-model",
            ),
        )
        self.log(
            kind="request",
            id=request_id,
            role=role,
            marker=marker,
            round=round_,
            stream=bool(body.get("stream")),
            n_messages=len(messages),
            n_tools=len(tools),
            bytes=len(json.dumps(body)),
        )
        if not body.get("stream"):
            await self.sleep(request.rng.uniform(0.3, 0.9))
            await _send_json(writer, "200 OK", request.event.plain(SHORT_ANSWER))
            self.log_done(request, "stop", 0.0)
            return
        steps = plan(role or "loop", sid8, turn, tools) if tools else []
        final = round_ >= len(steps)
        if not tools or (role is None and final):
            seconds = request.rng.uniform(0.3, 1.0)
        elif final:
            seconds = request.rng.uniform(3, 10)
        else:
            seconds = request.rng.uniform(0.5, 3)
        await self.stream(writer, request, seconds, None if final else steps[round_])

    async def stream(
        self,
        writer: asyncio.StreamWriter,
        request: _Request,
        seconds: float,
        call: tuple[str, JsonObject] | None,
    ) -> None:
        rng, event = request.rng, request.event
        await self.sleep(rng.uniform(0.3, 0.9))
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Cache-Control: no-cache\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        await _chunk(writer, event.chunk({"role": "assistant", "content": ""}))
        self.log(kind="first_byte", id=request.id)
        words_per_s = rng.uniform(60, 120)
        count = max(1, int(seconds * words_per_s))
        reasoning = int(count * REASONING_SHARE)
        start = time.perf_counter()
        pending: list[str] = []
        for index in range(count):
            word = rng.choice(WORDS)
            word += ".\n\n" if index % PARAGRAPH_WORDS == PARAGRAPH_WORDS - 1 else " "
            if index >= reasoning and index % STAMP_EVERY == STAMP_EVERY // 2:
                word += f"PERFTS{{{time.time():.4f}}} "
            key = "reasoning_content" if index < reasoning else "content"
            # Draw pacing jitter in both modes so the generated words stay identical.
            delay = (
                start + (index + 1) / words_per_s * rng.uniform(0.7, 1.3) / self.speed
            )
            if self.text_ack_for is not None:
                pending.append(word)
                if index + 1 in {reasoning, count}:
                    await _send_text(
                        writer,
                        event,
                        key,
                        "".join(pending),
                        self.text_ack_for(request.role, request.has_tools),
                    )
                    pending.clear()
                continue
            await _chunk(writer, event.chunk({key: word}))
            delay -= time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
        finish = "stop"
        if call is not None:
            name, args = call
            call_id = hashlib.sha1(
                f"{request.marker}|{request.round}|{request.id}".encode()
            ).hexdigest()[:20]
            tool_call = {
                "index": 0,
                "id": f"call_{call_id}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
            await _chunk(writer, event.chunk({"tool_calls": [tool_call]}))
            finish = "tool_calls"
            self.log(
                kind="tool_call",
                id=request.id,
                role=request.role,
                marker=request.marker,
                round=request.round,
                tool=name,
            )
        await _chunk(writer, event.chunk({}, finish=finish))
        await _chunk(writer, event.usage(count))
        await _chunk(writer, b"data: [DONE]\n\n")
        await _chunk(writer, b"")
        self.log_done(request, finish, time.perf_counter() - start)

    def log_done(self, request: _Request, finish: str, took_s: float) -> None:
        self.log(
            kind="done",
            id=request.id,
            role=request.role,
            marker=request.marker,
            round=request.round,
            finish=finish,
            took_s=round(took_s, 3),
        )


@dataclass(frozen=True)
class _Events:
    completion_id: str
    created: int
    model: str

    def _base(self, obj: str) -> JsonObject:
        return {
            "id": self.completion_id,
            "object": obj,
            "created": self.created,
            "model": self.model,
        }

    def chunk(self, delta: JsonObject, finish: str | None = None) -> bytes:
        payload = self._base("chat.completion.chunk")
        payload["choices"] = [{"index": 0, "delta": delta, "finish_reason": finish}]
        return b"data: " + json.dumps(payload).encode() + b"\n\n"

    def usage(self, completion_tokens: int) -> bytes:
        payload = self._base("chat.completion.chunk")
        payload["choices"] = []
        payload["usage"] = {
            "prompt_tokens": 2000,
            "completion_tokens": completion_tokens,
            "total_tokens": 2000 + completion_tokens,
        }
        return b"data: " + json.dumps(payload).encode() + b"\n\n"

    def plain(self, text: str) -> JsonObject:
        payload = self._base("chat.completion")
        payload["choices"] = [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ]
        payload["usage"] = {
            "prompt_tokens": 100,
            "completion_tokens": 1,
            "total_tokens": 101,
        }
        return payload


@dataclass(frozen=True)
class _Request:
    id: int
    role: str | None
    marker: str | None
    round: int
    rng: random.Random
    has_tools: bool
    event: _Events


async def _read_request(reader: asyncio.StreamReader) -> tuple[str, str, bytes] | None:
    line = await reader.readline()
    if not line:
        return None
    method, path, _ = line.decode("latin1").split(" ", 2)
    headers: dict[str, str] = {}
    while True:
        header = await reader.readline()
        if header in {b"\r\n", b"\n", b""}:
            break
        key, _, value = header.decode("latin1").partition(":")
        headers[key.strip().lower()] = value.strip()
    body = b""
    if "content-length" in headers:
        body = await reader.readexactly(int(headers["content-length"]))
    elif headers.get("transfer-encoding", "").lower() == "chunked":
        while True:
            size = int((await reader.readline()).strip().split(b";")[0], 16)
            if size == 0:
                await reader.readline()
                break
            body += await reader.readexactly(size)
            await reader.readline()
    return method, path, body


async def _send_json(
    writer: asyncio.StreamWriter, status: str, payload: JsonObject
) -> None:
    data = json.dumps(payload).encode()
    writer.write(
        f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(data)}\r\n\r\n".encode()
        + data
    )
    await writer.drain()


async def _send_text(
    writer: asyncio.StreamWriter,
    event: _Events,
    key: str,
    text: str,
    ack: TextAck | None,
) -> None:
    if ack is None:
        await _chunk(writer, event.chunk({key: text}))
        return
    split = len(text) // 2
    for append, part in enumerate((text[:split], text[split:])):
        async with ack(key, part, bool(append)):
            await _chunk(writer, event.chunk({key: part}))


async def _chunk(writer: asyncio.StreamWriter, payload: bytes) -> None:
    writer.write(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")
    await writer.drain()


async def serve(
    host: str,
    port: int,
    log_path: Path,
    seed: int,
    *,
    speed: float = 1.0,
    text_ack_for: TextAckFor | None = None,
) -> asyncio.Server:
    """Start the fake model on ``host:port`` (0 picks a free port); the caller closes the server."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path.open("a", buffering=1)
    model = FakeModel(log, seed, speed, text_ack_for=text_ack_for)
    server = await asyncio.start_server(model.handle, host, port, backlog=512)
    bound = server.sockets[0].getsockname()[1]
    model.log(kind="listening", port=bound, seed=seed)
    return server


async def serve_on(
    host: str,
    port: int,
    log_path: Path,
    seed: int,
    *,
    speed: float = 1.0,
    text_ack_for: TextAckFor | None = None,
    attempts: int = 5,
    delay_s: float = 1.0,
) -> asyncio.Server:
    """``serve`` on a port that must be this one, retried while another process holds it.

    A saved session keeps the port of the model it was generated against, so a resumed one calls
    it again: the port cannot be swapped for a free one. It was free a moment ago and is ours
    between runs, so a short wait outlasts anything else's use of it.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await serve(
                host, port, log_path, seed, speed=speed, text_ack_for=text_ack_for
            )
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            if attempt == attempts:
                raise RuntimeError(
                    f"port {port} is held by another process after {attempts} tries: "
                    "the fake model must listen where the sessions were generated"
                ) from error
            await asyncio.sleep(delay_s)
    raise AssertionError("unreachable")


def bound_port(server: asyncio.Server) -> int:
    return int(server.sockets[0].getsockname()[1])


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--speed", type=float, default=1.0)
    args = parser.parse_args()

    async def run() -> None:
        server = await serve(
            args.host, args.port, args.log, args.seed, speed=args.speed
        )
        async with server:
            await server.serve_forever()

    asyncio.run(run())


if __name__ == "__main__":
    main()
