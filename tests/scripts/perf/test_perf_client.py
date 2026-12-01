from __future__ import annotations

import asyncio
from collections import Counter
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from scripts.perf import client


class _Stdin:
    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    def write(self, data: bytes) -> None:
        self.frames.extend(json.loads(line) for line in data.decode().splitlines())

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return False


class _Process:
    def __init__(self) -> None:
        self.stdin = _Stdin()
        self.stdout = asyncio.StreamReader()
        self.returncode: int | None = None
        self.pid = 1


def _frame(channel: str, message: dict[str, Any]) -> bytes:
    return (json.dumps({"channelId": channel, "message": message}) + "\n").encode()


def _server(tmp_path: Path, **fields: Any) -> tuple[client.AppServer, _Process]:
    server = client.AppServer(
        tag="t",
        command=[],
        env={},
        cwd=tmp_path,
        stderr_path=tmp_path / "err",
        **fields,
    )
    process = _Process()
    server.process = process  # type: ignore[assignment]
    return server, process


async def _sent(process: _Process, count: int) -> list[dict[str, Any]]:
    for _ in range(1000):
        if len(process.stdin.frames) >= count:
            return [frame["message"] for frame in process.stdin.frames]
        await asyncio.sleep(0)
    raise AssertionError(f"sent {process.stdin.frames}, expected {count} frames")


def test_the_client_counts_the_bytes_the_server_wrote_and_its_notifications(
    tmp_path: Path,
) -> None:
    lines = [
        _frame("2", {"jsonrpc": "2.0", "method": "turn/completed", "params": {}}),
        _frame("2", {"jsonrpc": "2.0", "method": "session/updated", "params": {}}),
        _frame("3", {"jsonrpc": "2.0", "method": "turn/completed", "params": {}}),
        _frame("1", {"jsonrpc": "2.0", "id": 7, "result": {}}),
        b"not json\n",
    ]
    seen: list[tuple[str, str]] = []

    async def scenario() -> client.AppServer:
        server, process = _server(tmp_path)
        server.on_notification.append(
            lambda channel, method, _params: seen.append((channel, method))
        )
        process.stdout.feed_data(b"".join(lines))
        process.stdout.feed_eof()
        await server._read()
        return server

    server = asyncio.run(scenario())

    assert server.stdout_bytes == sum(len(line) for line in lines)
    assert server.notifications == Counter({"turn/completed": 2, "session/updated": 1})
    assert server.notification_bytes == Counter({
        "turn/completed": len(lines[0]) + len(lines[2]),
        "session/updated": len(lines[1]),
    })
    assert seen == [
        ("2", "turn/completed"),
        ("2", "session/updated"),
        ("3", "turn/completed"),
    ]


def test_initialize_introduces_the_client_it_was_given(tmp_path: Path) -> None:
    info = {"name": "desktop", "title": "Desktop", "version": "0"}
    account = {"organizationId": "o", "workspaceId": "w", "userId": "u"}

    async def scenario() -> list[dict[str, Any]]:
        server, process = _server(
            tmp_path,
            client_info=info,
            account=account,
            capabilities={"callbackKinds": ["approval"]},
        )
        reader = asyncio.create_task(server._read())
        initialize = asyncio.create_task(
            server.initialize("1", resume_left_turns=True, timeout=5)
        )
        [request] = await _sent(process, 1)
        process.stdout.feed_data(
            _frame("1", {"jsonrpc": "2.0", "id": request["id"], "result": {}})
        )
        await initialize
        process.stdout.feed_eof()
        await reader
        return await _sent(process, 2)

    request, initialized = asyncio.run(scenario())

    assert request["params"] == {
        "clientInfo": info,
        "account": account,
        "capabilities": {"callbackKinds": ["approval"], "resumeLeftTurns": True},
    }
    assert initialized == {"jsonrpc": "2.0", "method": "initialized", "params": {}}


def test_a_server_call_other_than_a_callback_is_refused(tmp_path: Path) -> None:
    async def scenario() -> list[dict[str, Any]]:
        server, process = _server(tmp_path)
        await server._answer(
            "2", {"jsonrpc": "2.0", "id": 5, "method": "elicitation/create"}
        )
        return await _sent(process, 1)

    [refused] = asyncio.run(scenario())

    assert refused["id"] == 5
    assert refused["error"]["code"] == "method_not_found"


def test_a_refused_approval_is_recorded_as_the_callback_failure(tmp_path: Path) -> None:
    call = {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "callback/call",
        "params": {
            "callback": {
                "callbackId": "c1",
                "sessionId": "s1",
                "detail": {"kind": "approval"},
            }
        },
    }

    async def scenario() -> client.AppServer:
        server, process = _server(tmp_path)
        reader = asyncio.create_task(server._read())
        answer = asyncio.create_task(server._answer("2", call))
        accepted, result = await _sent(process, 2)
        assert accepted["result"] == {"callbackId": "c1", "accepted": True}
        assert result["method"] == "callback/result"
        process.stdout.feed_data(
            _frame(
                "2",
                {
                    "jsonrpc": "2.0",
                    "id": result["id"],
                    "error": {"code": "invalid_params", "message": "boom"},
                },
            )
        )
        await answer
        process.stdout.feed_eof()
        await reader
        return server

    server = asyncio.run(scenario())

    assert server.callback_failure == (
        "answering callback/call failed: callback/result: invalid_params: boom"
    )


def test_a_request_the_server_never_answers_raises_no_answer(tmp_path: Path) -> None:
    async def scenario() -> list[client.RpcError]:
        raised: list[client.RpcError] = []
        server, process = _server(tmp_path)
        reader = asyncio.create_task(server._read())
        for timeout in (0.01, 5):
            request = asyncio.create_task(
                server.request("1", "session/list", {}, timeout=timeout)
            )
            if timeout == 5:
                await _sent(process, 2)
                process.stdout.feed_eof()
            try:
                await request
            except client.RpcError as error:
                raised.append(error)
        await reader
        process.returncode = 0
        try:
            await server.request("1", "session/list", {})
        except client.RpcError as error:
            raised.append(error)
        return raised

    timed_out, lost, exited = asyncio.run(scenario())

    assert isinstance(timed_out, client.NoAnswer)
    assert timed_out.code == "client_TimeoutError"
    for error in (lost, exited):
        assert isinstance(error, client.NoAnswer)
        assert error.code == "client_ConnectionError"


def test_an_error_answer_is_no_no_answer(tmp_path: Path) -> None:
    async def scenario() -> client.RpcError:
        server, process = _server(tmp_path)
        reader = asyncio.create_task(server._read())
        request = asyncio.create_task(server.request("1", "session/list", {}))
        [sent] = await _sent(process, 1)
        process.stdout.feed_data(
            _frame(
                "1",
                {
                    "jsonrpc": "2.0",
                    "id": sent["id"],
                    "error": {"code": "client_gone", "message": "boom"},
                },
            )
        )
        process.stdout.feed_eof()
        try:
            await request
        except client.RpcError as error:
            await reader
            return error
        raise AssertionError("the error answer did not raise")

    error = asyncio.run(scenario())

    assert type(error) is client.RpcError
    assert error.code == "client_gone"


def test_a_malformed_server_call_is_recorded_as_the_callback_failure(
    tmp_path: Path,
) -> None:
    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "callback/call",
        "params": {"callback": ["not", "an", "object"]},
    }

    async def scenario() -> client.AppServer:
        server, _process = _server(tmp_path)
        await server._answer("2", call)
        return server

    server = asyncio.run(scenario())

    assert server.callback_failure == (
        "answering callback/call failed: 'list' object has no attribute 'get'"
    )


def test_no_answer_is_named_after_the_exception_that_stood_for_the_answer() -> None:
    error = client.NoAnswer.of("session/list", TimeoutError("nothing in 5 s"))

    assert error.method == "session/list"
    assert error.code == "client_TimeoutError"
    assert error.error == {"code": "client_TimeoutError", "message": "nothing in 5 s"}


def test_a_failure_answering_a_server_call_is_logged_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "callback/call",
        "params": {"callback": ["not", "an", "object"]},
    }

    async def scenario() -> client.AppServer:
        server, _process = _server(tmp_path)
        await server._answer("2", call)
        return server

    with caplog.at_level(logging.WARNING, logger=client.__name__):
        server = asyncio.run(scenario())

    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (logging.WARNING, server.callback_failure)
    ]
