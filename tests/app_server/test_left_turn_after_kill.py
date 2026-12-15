"""A Session whose process is killed while a Turn runs keeps a Turn in progress
and its last action unresolved. When that action is a tool call the Runtime
had refused (an ``ask_user_question`` whose question lacks ``question``), the
reopening must not take the refused call for a question to ask again.

The in-process harness interrupts the Turn on close, so this drives real app
server processes and kills the first one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import inspect
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from typing import Any

import pytest
import pytest_asyncio
import uvicorn

from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import ClientCapabilities, ClientInfo
from vibe.app_server.transport import StdioJsonRpcTransport

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(120)]

_NO_QUESTION = json.dumps({
    "questions": [{"header": "Reply", "options": [{"label": "Post it"}]}]
})


def _last_user_text(body: dict[str, Any]) -> str:
    messages = body.get("messages") or []
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return " ".join(
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict)
                )
            return ""
    return ""


class _FakeModel:
    """Answers the first request with a question call lacking ``question``; the
    request that follows (the refusal came back) waits for ``release``.
    """

    def __init__(self) -> None:
        self.requests = 0
        self.release = threading.Event()
        self.port = 0
        self.user_texts: list[str] = []

    async def completions(self, request: Any) -> Any:
        from starlette.responses import StreamingResponse

        self.requests += 1
        self.user_texts.append(_last_user_text(await request.json()))
        if self.requests == 1:
            message: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-no-question",
                        "type": "function",
                        "function": {
                            "name": "ask_user_question",
                            "arguments": _NO_QUESTION,
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            await asyncio.get_running_loop().run_in_executor(
                None, self.release.wait, 60
            )
            message = {"role": "assistant", "content": "Done after the refusal"}
            finish = "stop"

        def event(delta: dict[str, Any], finish: str | None = None) -> str:
            chunk: dict[str, Any] = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "model": "fake",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            if finish is not None:
                chunk["usage"] = {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                }
            return f"data: {json.dumps(chunk)}\n\n"

        if self.requests == 1:
            call = message["tool_calls"][0]
            frames = [
                event({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call["id"],
                            "type": "function",
                            "function": {
                                "name": call["function"]["name"],
                                "arguments": "",
                            },
                        }
                    ],
                }),
                event({
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {"arguments": call["function"]["arguments"]},
                        }
                    ]
                }),
            ]
        else:
            frames = [
                event({"role": "assistant", "content": ""}),
                event({"content": message["content"]}),
            ]
        frames.append(event({}, finish))
        frames.append("data: [DONE]\n\n")
        return StreamingResponse(iter(frames), media_type="text/event-stream")

    async def models(self, request: Any) -> Any:
        from starlette.responses import JSONResponse

        return JSONResponse({
            "object": "list",
            "data": [{"id": "fake", "object": "model"}],
        })


@pytest_asyncio.fixture
async def fake_model() -> AsyncIterator[_FakeModel]:
    from starlette.applications import Starlette
    from starlette.routing import Route

    model = _FakeModel()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    app = Starlette(
        routes=[
            Route("/v1/chat/completions", model.completions, methods=["POST"]),
            Route("/v1/models", model.models),
        ]
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        await asyncio.sleep(0.05)
    model.port = port
    try:
        yield model
    finally:
        server.should_exit = True
        thread.join(10)


def _home(tmp_path: Path, port: int) -> tuple[Path, Path]:
    import tomli_w

    home, vibe_home, project = (
        tmp_path / "home",
        tmp_path / "vibe",
        tmp_path / "project",
    )
    for folder in (home, vibe_home, project):
        folder.mkdir()
    (vibe_home / "config.toml").write_text(
        tomli_w.dumps({
            "active_model": "fake",
            "enable_telemetry": False,
            "enable_update_checks": False,
            "auto_worktree": False,
            "providers": [
                {
                    "name": "fake-local",
                    "api_base": f"http://127.0.0.1:{port}/v1",
                    "api_key_env_var": "FAKE_PROVIDER_API_KEY",
                    "api_style": "openai",
                    "backend": "generic",
                }
            ],
            "models": [
                {
                    "alias": "fake",
                    "name": "fake",
                    "provider": "fake-local",
                    "input_price": 0,
                    "output_price": 0,
                }
            ],
        }),
        encoding="utf-8",
    )
    return home, vibe_home


class _Channel:
    """One channel of the multiplexed stdio stream Desktop uses."""

    def __init__(self, transport: Any) -> None:
        self._transport = transport

    async def send(self, message: dict[str, Any]) -> None:
        await self._transport.send({"channelId": "1", "message": message})

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        async for frame in self._transport.messages():
            if frame.get("message") is not None:
                yield frame["message"]

    async def close(self) -> None:
        await self._transport.send({"channelId": "1", "message": None})
        await self._transport.close()


class _AppServer:
    def __init__(self, home: Path, vibe_home: Path) -> None:
        self._home, self._vibe_home = home, vibe_home
        self.process: subprocess.Popen[bytes] | None = None
        self.client: AppServerClient | None = None

    async def start(self) -> AppServerClient:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"LOG_LEVEL", "NODE_ENV", "PYTHONPATH", "VIRTUAL_ENV"}
        }
        env.update({
            "HOME": str(self._home),
            "VIBE_HOME": str(self._vibe_home),
            "FAKE_PROVIDER_API_KEY": "x",
            "MISTRAL_API_KEY": "",
            "VIBE_TEST_DISABLE_KEYRING": "1",
            "PYTHONUNBUFFERED": "1",
        })
        stderr = open(self._home / "stderr.log", "ab")
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from vibe.app_server.stdio import main; main()",
                "--multiplex",
            ],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
        )
        stderr.close()
        transport = StdioJsonRpcTransport(self.process.stdout, self.process.stdin)  # type: ignore[arg-type]
        client = AppServerClient(_Channel(transport))
        await client.start()
        await client.initialize(
            ClientInfo(name="vibe_desktop", version="qa"), ClientCapabilities()
        )
        await client.notify("initialized")
        self.client = client
        return client

    def kill(self) -> None:
        if self.process is not None:
            self.process.kill()
            self.process.wait()

    async def stop(self) -> None:
        if self.client is not None:
            await self.client.close()
        if self.process is not None and self.process.poll() is None:
            self.kill()


async def _turn_in_progress_with_a_refused_question(
    client: AppServerClient, project: Path, model: _FakeModel
) -> str:
    started = await client.request(
        "session/start", {"agentConfig": {"cwd": str(project)}}
    )
    session_id = started["state"]["session"]["id"]
    await client.request(
        "turn/start",
        {
            "sessionId": session_id,
            "message": [{"type": "text", "text": "ask me something"}],
        },
    )
    for _ in range(300):
        if model.requests >= 2:
            return session_id
        await asyncio.sleep(0.1)
    raise AssertionError("the model was not asked again after its refused call")


def _refused_call_on_disk(vibe_home: Path, session_id: str) -> bool:
    journals = vibe_home / "logs" / "session" / "unified" / session_id / "journal"
    for journal in journals.glob("*.jsonl"):
        for line in journal.read_text().splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("type") != "projection_delta":
                continue
            for change in record["payload"].get("delta", []):
                entry = change.get("entry") or {}
                error = (entry.get("state") or {}).get("error") or {}
                if (
                    entry.get("id") == "effect-rejected-call-no-question"
                    and error.get("code") == "invalid_tool_call"
                ):
                    return True
    return False


async def _wait_until(check: Callable[[], Any], failure: str) -> None:
    for _ in range(300):
        reached = check()
        if inspect.isawaitable(reached):
            reached = await reached
        if reached:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(failure)


async def _turn_of_entry_is_completed(
    client: AppServerClient, session_id: str, input_entry_id: str
) -> bool:
    read = await client.request("session/read", {"sessionId": session_id})
    return any(
        turn.get("inputEntryId") == input_entry_id and turn["status"] == "completed"
        for turn in read["state"]["turns"]
    )


async def test_a_killed_turn_whose_last_call_was_refused_reopens(
    tmp_path: Path, fake_model: _FakeModel
) -> None:
    """*Prepare*: A Session killed while its Turn ran, its last action a
    refused ``ask_user_question`` call.
    *Do*: Restart the app server, read, resume and send a message.
    *Assert*: The Session reopens with the turn in progress and no open
        question, and the message gets its answer.
    """
    home, vibe_home = _home(tmp_path, fake_model.port)
    stores = vibe_home / "logs" / "session" / "unified"
    first = _AppServer(home, vibe_home)
    try:
        client = await first.start()
        session_id = await _turn_in_progress_with_a_refused_question(
            client, tmp_path / "project", fake_model
        )

        def store_holds_the_refused_call() -> bool:
            summary = stores / session_id / "listing-summary.json"
            if not summary.exists() or not _refused_call_on_disk(vibe_home, session_id):
                return False
            status = json.loads(summary.read_text())["entry"]["session"]["status"]
            return status["type"] == "running" and bool(status["activeTurnId"])

        await _wait_until(
            store_holds_the_refused_call,
            "the store does not hold the running turn and its refused call",
        )
    finally:
        first.kill()

    summary = json.loads((stores / session_id / "listing-summary.json").read_text())
    status = summary["entry"]["session"]["status"]
    assert status["type"] == "running"
    assert status["activeTurnId"]

    second = _AppServer(home, vibe_home)
    try:
        client = await second.start()
        read = await client.request(
            "session/read",
            {
                "sessionId": session_id,
                "history": {"limit": 50, "direction": "backward"},
            },
        )
        assert read["state"]["turns"][-1]["status"] == "interrupted"

        resumed = await client.request(
            "session/resume", {"sessionId": session_id, "historyLimit": 200}
        )
        assert resumed["state"]["turns"][-1]["status"] == "in_progress"
        assert resumed["state"].get("activeCallbacks") in (None, [])
        await _wait_until(
            lambda: fake_model.requests >= 3,
            "the resumed turn did not continue after the refused call",
        )

        fake_model.release.set()
        await client.request(
            "session/turn/enqueue",
            {
                "sessionId": session_id,
                "idempotencyKey": "after-kill",
                "entries": [
                    {
                        "role": "user",
                        "entryId": "after-kill",
                        "content": [{"type": "text", "text": "hello again"}],
                    }
                ],
            },
        )
        await _wait_until(
            lambda: any("hello again" in text for text in fake_model.user_texts),
            "the message never reached the model",
        )
        await _wait_until(
            lambda: _turn_of_entry_is_completed(client, session_id, "after-kill"),
            "the turn that took the message did not complete",
        )
    finally:
        await second.stop()
