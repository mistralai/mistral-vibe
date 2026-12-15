"""The fake model of the sessions benchmark (``scripts.perf.sessions``).

An OpenAI-compatible streaming server on 127.0.0.1 that runs on its own thread and event loop,
so the driver's event loop does not delay its requests or its pacing. Both still share one
interpreter, so the model also measures its own loop lag and the chunk interval it achieves, and
the driver flags a step where the model could not keep up.

Every turn the driver sends carries a marker, ``BENCH:<label>:<turn>:<profile>:<tools>``, and the
model reads everything it needs from it:

- ``profile`` sets the stream: ``normal`` (32 chunks of 38 characters every 20 ms, like
  ``benchmark_app_server_multiplex.py``), ``saturated`` (32 chunks of 608 characters every 2 ms),
  ``agent`` (``normal``, after the model thinks 1 s before every answer, tool calls included, as
  a real model takes time to its first token) or ``fast`` (one chunk, no delay, to build history
  quickly);
- ``tools`` = 1 makes the first round answer with one shell tool call (``sleep 0.5``); when
  the model knows MCP servers (``mcp_servers``), the next round calls each of them once through
  ``run_typescript``, which starts them; the last round streams the text. A tool the request does
  not offer is recorded in ``errors`` instead of being skipped silently.

Every streamed chunk starts with ``BENCHTS{<perf_counter>|<label>.<turn>.<round>.<chunk>}``: the
time the model wrote it, and an id unique to that chunk (two chunks can share a time when the
model falls behind and writes them back to back). The driver runs in the same process, so
``time.perf_counter()`` is one clock for both. The model records when each request is fully
received (``requests``), when each tool-call round ends (``tool_rounds``) and how each text round
was paced (``streams``).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import re
import threading
import time
from typing import Any

from scripts.perf.budget.fake_model import _chunk, _read_request, _send_json

STAMP = "BENCHTS{{{:.6f}|{}}}"
TOOL_COMMAND = "sleep 0.5"
TOOL_SECONDS = 0.5
LAG_TICK_S = 0.01


@dataclass(frozen=True)
class Profile:
    chunks: int
    chars: int
    interval_s: float
    think_s: float = 0.0
    """How long the model waits before it answers (its time to the first token)."""


PROFILES = {
    "normal": Profile(chunks=32, chars=38, interval_s=0.020),
    "saturated": Profile(chunks=32, chars=608, interval_s=0.002),
    "agent": Profile(chunks=32, chars=38, interval_s=0.020, think_s=1.0),
    "fast": Profile(chunks=1, chars=38, interval_s=0.0),
}
MARKER = re.compile(rf"BENCH:([A-Za-z0-9_-]+):(\d+):({'|'.join(PROFILES)}):([01])")

_FILLER = "benchmark response "


@dataclass(frozen=True)
class ModelRequest:
    t: float
    """``perf_counter`` when the request was fully received."""
    label: str
    turn: int
    round: int


@dataclass(frozen=True)
class ToolRound:
    t_done: float
    label: str
    turn: int
    round: int
    tool_s: float
    """How long the tool itself takes, left out of the tool turnaround."""


@dataclass(frozen=True)
class StreamRound:
    """How one text round was paced: the achieved interval against the profile's."""

    t_done: float
    label: str
    turn: int
    target_interval_ms: float
    achieved_interval_ms: float


@dataclass(frozen=True)
class MarkedTurn:
    label: str
    turn: int
    profile: str
    tools: bool
    round: int


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return ""


def _sse(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


def _delta(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {"choices": [{"delta": delta, "index": 0, "finish_reason": finish}]}


def _tool_names(body: dict[str, Any]) -> set[str]:
    return {
        str((tool.get("function") or {}).get("name"))
        for tool in body.get("tools") or []
        if isinstance(tool, dict)
    }


_SHORT_ANSWER: dict[str, Any] = {
    "id": "chatcmpl-sessions",
    "object": "chat.completion",
    "created": 0,
    "model": "perf-model",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Done."},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 1},
}


def _marked_turn(messages: list[dict[str, Any]]) -> MarkedTurn | None:
    """The marker of the last user message, and the round: tool calls answered since."""
    last_user = max(
        (i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1
    )
    if last_user < 0:
        return None
    found = MARKER.search(_text(messages[last_user].get("content")))
    if found is None:
        return None
    rounds = sum(
        1
        for m in messages[last_user + 1 :]
        if m.get("role") == "assistant" and m.get("tool_calls")
    )
    return MarkedTurn(
        found.group(1),
        int(found.group(2)),
        found.group(3),
        found.group(4) == "1",
        rounds,
    )


async def _write_tool_call(
    writer: asyncio.StreamWriter, turn: MarkedTurn, name: str, arguments: dict[str, Any]
) -> None:
    tool_call = {
        "index": 0,
        "id": f"call_{turn.label}_{turn.turn}_{turn.round}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }
    _chunk(writer, _sse(_delta({"role": "assistant", "tool_calls": [tool_call]})))
    done = _delta({}, "tool_calls")
    done["usage"] = {"prompt_tokens": 50, "completion_tokens": 20}
    _chunk(writer, _sse(done) + b"data: [DONE]\n\n")
    _chunk(writer, b"")
    await writer.drain()


async def _write_text(
    writer: asyncio.StreamWriter, profile: Profile, turn: MarkedTurn | None
) -> float:
    """Stream ``profile``'s chunks, each with its time and id; return the ms between chunks."""
    prefix = f"{turn.label}.{turn.turn}.{turn.round}" if turn else "unmarked"
    filler = (_FILLER * (profile.chars // len(_FILLER) + 1))[: profile.chars]
    start = time.perf_counter()
    for index in range(profile.chunks):
        content = STAMP.format(time.perf_counter(), f"{prefix}.{index}") + " " + filler
        _chunk(writer, _sse(_delta({"content": content})))
        await writer.drain()
        if profile.interval_s:
            delay = start + (index + 1) * profile.interval_s - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
    elapsed = time.perf_counter() - start
    done = _delta({}, "stop")
    done["usage"] = {"prompt_tokens": 50, "completion_tokens": 512}
    _chunk(writer, _sse(done) + b"data: [DONE]\n\n")
    _chunk(writer, b"")
    await writer.drain()
    return elapsed / profile.chunks * 1000


class SessionsFakeModel:
    """Start with ``start()``; its records grow while it serves (appends only, read by copy)."""

    def __init__(self, mcp_servers: tuple[str, ...] = ()) -> None:
        self.mcp_servers = mcp_servers
        self.requests: list[ModelRequest] = []
        self.tool_rounds: list[ToolRound] = []
        self.streams: list[StreamRound] = []
        self.lag: list[tuple[float, float]] = []
        """(``perf_counter``, ms) overshoot of a 10 ms sleep on the model's own loop."""
        self.errors: list[str] = []
        self.port = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        ready = threading.Event()

        def run() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            self._server = loop.run_until_complete(
                asyncio.start_server(self._handle, "127.0.0.1", 0, backlog=1024)
            )
            self.port = int(self._server.sockets[0].getsockname()[1])
            loop.create_task(self._lag_monitor())
            ready.set()
            loop.run_forever()
            # Server.wait_closed() waits for every connection on 3.12; a client keeping its
            # connection open would hold the shutdown, so cancel the handlers instead.
            self._server.close()
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

        self._thread = threading.Thread(
            target=run, name="sessions-fake-model", daemon=True
        )
        self._thread.start()
        ready.wait(10)
        if not self.port:
            raise RuntimeError("the fake model did not start")
        return self.port

    def stop(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(10)

    async def _lag_monitor(self) -> None:
        while True:
            start = time.perf_counter()
            await asyncio.sleep(LAG_TICK_S)
            now = time.perf_counter()
            self.lag.append((now, (now - start - LAG_TICK_S) * 1000))

    def _tool_call(
        self, body: dict[str, Any], turn: MarkedTurn
    ) -> tuple[str, dict[str, Any], float] | None:
        """The tool call of this round of a turn with tools, or None for the text round."""
        names = _tool_names(body)
        shell = next((name for name in ("bash", "shell") if name in names), None)
        mcp_round = 1 if shell is not None else 0
        if turn.round == 0:
            if shell is None:
                self.errors.append(
                    f"{turn.label}#{turn.turn}: tools asked, but no bash or shell tool offered"
                )
            else:
                return shell, {"command": TOOL_COMMAND}, TOOL_SECONDS
        if turn.round == mcp_round and self.mcp_servers:
            if "run_typescript" not in names:
                self.errors.append(
                    f"{turn.label}#{turn.turn}: MCP servers set, but no run_typescript offered"
                )
                return None
            calls = ", ".join(
                f"tools.mcp_{name}.{name}_echo({{text: '{turn.label}-{turn.turn}'}})"
                for name in self.mcp_servers
            )
            code = f"async function main() {{ return await Promise.all([{calls}]); }}"
            return "run_typescript", {"code": code}, 0.0
        return None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while request := await _read_request(reader):
                method, path, raw, _ = request
                t_received = time.perf_counter()
                if not (
                    method == "POST" and path.rstrip("/").endswith("chat/completions")
                ):
                    _send_json(writer, {"object": "list", "data": []})
                    await writer.drain()
                    continue
                body = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                await self._answer(body, t_received, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as error:
            self.errors.append(f"{type(error).__name__}: {error}")
        finally:
            writer.close()

    async def _answer(
        self, body: dict[str, Any], t_received: float, writer: asyncio.StreamWriter
    ) -> None:
        if not body.get("stream"):
            _send_json(writer, _SHORT_ANSWER)
            await writer.drain()
            return
        turn = _marked_turn(body.get("messages") or [])
        if turn is not None:
            self.requests.append(
                ModelRequest(t_received, turn.label, turn.turn, turn.round)
            )
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
        )
        profile = PROFILES[turn.profile if turn else "fast"]
        if profile.think_s:
            await writer.drain()
            await asyncio.sleep(profile.think_s)
        call = self._tool_call(body, turn) if turn is not None and turn.tools else None
        if turn is not None and call is not None:
            await _write_tool_call(writer, turn, *call[:2])
            self.tool_rounds.append(
                ToolRound(
                    time.perf_counter(), turn.label, turn.turn, turn.round, call[2]
                )
            )
            return
        achieved = await _write_text(writer, profile, turn)
        if turn is not None and profile.interval_s:
            self.streams.append(
                StreamRound(
                    time.perf_counter(),
                    turn.label,
                    turn.turn,
                    profile.interval_s * 1000,
                    achieved,
                )
            )


def marker(label: str, turn: int, profile: str, *, tools: bool) -> str:
    return f"BENCH:{label}:{turn}:{profile}:{int(tools)}"
