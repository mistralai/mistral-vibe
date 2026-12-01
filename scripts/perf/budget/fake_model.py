"""A scripted OpenAI-compatible model with no latency, for the budget workload.

Each user message carries a marker ``BUDGET:<role>:<turn>``. The model counts
the assistant tool calls after the last marked user message (the round) and
plays that round of the role's script: one tool call, or the final answer once
the script is done. A turn resumed after a restart carries on where it stopped.

The ``stall`` role holds its first request open until the connection drops (an
app server quit mid-turn); later requests for the same marker answer at once.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

_MARKER = re.compile(r"BUDGET:([a-z_]+):(\d+)")
_DONE = "data: [DONE]\n\n"


def script(role: str, turn: int, tools: set[str]) -> list[tuple[str, dict[str, Any]]]:
    read = _first(tools, "read_file", "read")
    bash = _first(tools, "bash", "shell")
    write = _first(tools, "write_file", "write")
    edit = _first(tools, "edit", "search_replace")
    code = _first(tools, "run_typescript")
    path = f"notes/turn-{turn}.md"
    plans: dict[str, list[tuple[str | None, dict[str, Any]]]] = {
        "reader": [
            (read, {"path": "README.md"}),
            (bash, {"command": "git status --short"}),
        ],
        "editor": [
            (write, {"path": path, "content": "first line\nsecond line\n"}),
            (
                edit,
                {
                    "file_path": path,
                    "old_string": "second line",
                    "new_string": "edited line",
                },
            ),
        ],
        "spawner": [(code, {"code": _spawn_program(turn)})],
        "child": [(read, {"path": "README.md"})],
        "shell": [(bash, {"command": "git log --oneline -3"})],
        "stall": [(bash, {"command": "git status --short"})],
    }
    return [(name, args) for name, args in plans.get(role, []) if name is not None]


def _spawn_program(turn: int) -> str:
    return (
        "async function main() {\n"
        f"  return await tools.agents.spawn({{name: 'child-{turn}', "
        f"message: 'BUDGET:child:{turn} read the README', "
        "instructions: 'You read files and report briefly.'});\n"
        "}"
    )


def _first(tools: set[str], *names: str) -> str | None:
    return next((name for name in names if name in tools), None)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def turn_state(messages: list[dict[str, Any]]) -> tuple[str | None, int, int]:
    """(role, turn, round) from the last marked user message."""
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") != "user":
            continue
        match = _MARKER.search(_text(messages[index].get("content")))
        if match:
            rounds = sum(
                1
                for m in messages[index + 1 :]
                if m.get("role") == "assistant" and m.get("tool_calls")
            )
            return match[1], int(match[2]), rounds
    return None, 0, 0


def _fit(schema: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties") or {}
    if not properties:
        return args
    fitted = {}
    for key, value in args.items():
        if key in properties:
            fitted[key] = value
        elif key in {"path", "file_path"}:
            alternative = next(
                (k for k in ("path", "file_path", "filename") if k in properties), None
            )
            if alternative:
                fitted[alternative] = value
    return fitted


class FakeModel:
    def __init__(self) -> None:
        self.port = 0
        self.requests = 0
        self.received_bytes = 0
        self.stalled = asyncio.Event()
        self._stalled_markers: set[str] = set()
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while request := await _read_request(reader):
                method, path, body, size = request
                self.received_bytes += size
                if method == "POST" and path.rstrip("/").endswith("chat/completions"):
                    self.requests += 1
                    await self._complete(reader, writer, json.loads(body or b"{}"))
                else:
                    _send_json(writer, {"object": "list", "data": []})
                    await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def _complete(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        body: dict[str, Any],
    ) -> None:
        messages = body.get("messages") or []
        tools = {
            t["function"]["name"]: t["function"].get("parameters") or {}
            for t in body.get("tools") or []
            if (t.get("function") or {}).get("name")
        }
        role, turn, round_ = turn_state(messages)
        if not body.get("stream"):
            _send_json(writer, _completion("Short answer."))
            await writer.drain()
            return
        marker = f"{role}:{turn}"
        if role == "stall" and marker not in self._stalled_markers:
            self._stalled_markers.add(marker)
            self.stalled.set()
            while data := await reader.read(65536):
                self.received_bytes += len(data)
            return
        plan = script(role, turn, set(tools)) if role else []
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
        )
        _chunk(writer, _event({"role": "assistant", "content": ""}))
        if round_ < len(plan):
            name, args = plan[round_]
            call = {
                "index": 0,
                "id": f"call_{role}_{turn}_{round_}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(_fit(tools[name], args)),
                },
            }
            _chunk(writer, _event({"tool_calls": [call]}))
            finish = "tool_calls"
        else:
            _chunk(writer, _event({"content": f"Done with {role} turn {turn}."}))
            finish = "stop"
        _chunk(writer, _event({}, finish=finish))
        _chunk(
            writer,
            _event(
                {},
                usage={
                    "prompt_tokens": 1000,
                    "completion_tokens": 10,
                    "total_tokens": 1010,
                },
            ),
        )
        _chunk(writer, _DONE.encode())
        _chunk(writer, b"")
        await writer.drain()


async def _read_request(
    reader: asyncio.StreamReader,
) -> tuple[str, str, bytes, int] | None:
    """The request's method, path and body, and how many bytes it took on the wire."""
    line = await reader.readline()
    if not line:
        return None
    received = len(line)
    method, path, _ = line.decode("latin1").split(" ", 2)
    headers = {}
    while True:
        header = await reader.readline()
        received += len(header)
        if header in {b"\r\n", b"\n", b""}:
            break
        key, _, value = header.decode("latin1").partition(":")
        headers[key.strip().lower()] = value.strip()
    body = b""
    if "content-length" in headers:
        body = await reader.readexactly(int(headers["content-length"]))
        received += len(body)
    elif headers.get("transfer-encoding", "").lower() == "chunked":
        while True:
            size_line = await reader.readline()
            received += len(size_line)
            size = int(size_line.strip().split(b";")[0], 16)
            if not size:
                break
            body += await reader.readexactly(size)
            received += size + len(await reader.readline())
        received += len(await reader.readline())
    return method, path, body, received


def _completion(text: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-budget",
        "object": "chat.completion",
        "created": 0,
        "model": "fake-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 3, "total_tokens": 103},
    }


def _event(
    delta: dict[str, Any],
    finish: str | None = None,
    usage: dict[str, int] | None = None,
) -> bytes:
    event: dict[str, Any] = {
        "id": "chatcmpl-budget",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "fake-model",
        "choices": []
        if usage
        else [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if usage:
        event["usage"] = usage
    return b"data: " + json.dumps(event).encode() + b"\n\n"


def _chunk(writer: asyncio.StreamWriter, payload: bytes) -> None:
    writer.write(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")


def _send_json(writer: asyncio.StreamWriter, body: dict[str, Any]) -> None:
    data = json.dumps(body).encode()
    writer.write(
        f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n".encode()
        + data
    )
