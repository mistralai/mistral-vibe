"""A multiplexed app-server process driven over its public stdio JSON-RPC protocol.

The perf tool talks to the app server only through this protocol, the way Vibe Desktop does: one
process, many channels, each channel ``initialize``d before use. Nothing here imports the app
server, so the same driver works on any build and on any runtime behind the Session API.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import signal
import time
from typing import Any

logger = logging.getLogger(__name__)

JsonObject = dict[str, Any]
NotificationHandler = Callable[[str, str, JsonObject], None]

CLIENT_INFO: JsonObject = {
    "name": "vibe_perf",
    "title": "Vibe perf bench",
    "version": "1",
}
CAPABILITIES: JsonObject = {
    "callbackKinds": ["approval", "user_input"],
    "clientTools": [],
    "disabledNotifications": [],
    "sessionSpawn": True,
    "sessionPeers": True,
    "childSessionEvents": True,
}
CATALOGUE_CHANNEL = "1"
# Sessions belong to the account a connection initializes with: scheduled loops and left turns resume
# only for their owner, so every connection of the bench uses the same fake one.
ACCOUNT: JsonObject = {
    "organizationId": "perf-org",
    "workspaceId": "perf-workspace",
    "userId": "perf-user",
}


class RpcError(Exception):
    def __init__(self, method: str, error: JsonObject) -> None:
        super().__init__(f"{method}: {error.get('code')}: {error.get('message')}")
        self.method = method
        self.code = str(error.get("code"))
        self.error = error


class NoAnswer(RpcError):
    """The server did not answer: the request timed out or the connection was lost."""

    @classmethod
    def of(cls, method: str, exc: BaseException) -> NoAnswer:
        """The answer ``method`` did not get, as ``exc`` reported it."""
        return cls(
            method, {"code": f"client_{type(exc).__name__}", "message": str(exc)}
        )


@dataclass
class RequestLog:
    """One request as the client saw it; the scenario writes these to requests.jsonl."""

    server: str
    channel: str
    method: str
    kind: str
    t_send: float
    ms: float | None
    error: str | None


@dataclass(eq=False)
class AppServer:
    """One ``vibe-app-server --multiplex`` child process.

    ``command`` is the full argv; ``env`` is the complete environment. Requests are logged through
    ``on_request`` and every notification goes to the handlers in ``on_notification``. Each channel
    initializes as ``client_info`` for ``account``, with ``capabilities``.
    """

    tag: str
    command: Sequence[str]
    env: Mapping[str, str]
    cwd: Path
    stderr_path: Path
    on_request: Callable[[RequestLog], None] = lambda _log: None
    on_notification: list[NotificationHandler] = field(default_factory=list)
    approve: bool = True
    process: asyncio.subprocess.Process | None = None
    pid: int | None = None
    t_spawn: float = 0.0
    _pending: dict[tuple[str, int], asyncio.Future[JsonObject]] = field(
        default_factory=dict
    )
    _sequence: int = 0
    _next_channel: int = 2
    _reader: asyncio.Task[None] | None = None
    _closed: dict[str, asyncio.Event] = field(default_factory=dict)
    _answers: set[asyncio.Task[None]] = field(default_factory=set)
    client_info: JsonObject = field(default_factory=lambda: dict(CLIENT_INFO))
    account: JsonObject = field(default_factory=lambda: dict(ACCOUNT))
    capabilities: JsonObject = field(default_factory=lambda: dict(CAPABILITIES))
    initialize_params: JsonObject = field(default_factory=dict)
    """Added to every channel's ``initialize`` params (the shared server's ``environment``)."""
    stdout_bytes: int = 0
    """Every byte read from the server's stdout, framed or not."""
    notifications: Counter[str] = field(default_factory=Counter)
    """Notifications received, by method."""
    notification_bytes: Counter[str] = field(default_factory=Counter)
    """Their bytes on stdout, by method."""
    callback_failure: str | None = None
    """How answering the last server call that failed went wrong."""

    async def start(self) -> None:
        self.t_spawn = time.time()
        with self.stderr_path.open("ab") as stderr:
            self.process = await asyncio.create_subprocess_exec(
                *self.command,
                cwd=self.cwd,
                env=dict(self.env),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr,
                limit=512 * 1024 * 1024,
                start_new_session=True,
            )
        self.pid = self.process.pid
        self._reader = asyncio.create_task(self._read())

    @property
    def alive(self) -> bool:
        return self.process is not None and self.process.returncode is None

    def new_channel(self) -> str:
        channel = str(self._next_channel)
        self._next_channel += 1
        return channel

    async def send(self, channel: str, message: JsonObject | None) -> None:
        process = self.process
        if process is None or process.stdin is None or process.returncode is not None:
            raise ConnectionError("app server is not running")
        if process.stdin.is_closing():
            raise ConnectionError("app server stdin is closed")
        frame = {"channelId": channel, "message": message}
        process.stdin.write((json.dumps(frame) + "\n").encode())
        await process.stdin.drain()

    async def request(
        self,
        channel: str,
        method: str,
        params: JsonObject,
        *,
        kind: str | None = None,
        timeout: float = 300.0,
    ) -> JsonObject:
        """Send one request and return its ``result``; raise ``RpcError`` on an error answer."""
        self._sequence += 1
        request_id = self._sequence
        future: asyncio.Future[JsonObject] = asyncio.get_running_loop().create_future()
        self._pending[channel, request_id] = future
        t_send = time.time()
        error: str | None = None
        try:
            await self.send(
                channel,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                },
            )
            message = await asyncio.wait_for(future, timeout)
        except (TimeoutError, ConnectionError) as exc:
            self._pending.pop((channel, request_id), None)
            no_answer = NoAnswer.of(method, exc)
            self._log(channel, method, kind, t_send, None, no_answer.code)
            raise no_answer from exc
        ms = (time.time() - t_send) * 1000
        if "error" in message:
            error = str((message["error"] or {}).get("code"))
            self._log(channel, method, kind, t_send, ms, error)
            raise RpcError(method, message["error"] or {})
        self._log(channel, method, kind, t_send, ms, None)
        return message.get("result") or {}

    def _log(
        self,
        channel: str,
        method: str,
        kind: str | None,
        t_send: float,
        ms: float | None,
        error: str | None,
    ) -> None:
        self.on_request(
            RequestLog(
                self.tag,
                channel,
                method,
                kind or method,
                round(t_send, 4),
                None if ms is None else round(ms, 1),
                error,
            )
        )

    async def initialize(
        self,
        channel: str,
        *,
        resume_left_turns: bool = False,
        extra_capabilities: Mapping[str, Any] | None = None,
        timeout: float = 300.0,
    ) -> JsonObject:
        capabilities = dict(self.capabilities)
        if resume_left_turns:
            capabilities["resumeLeftTurns"] = True
        capabilities.update(extra_capabilities or {})
        self._closed[channel] = asyncio.Event()
        result = await self.request(
            channel,
            "initialize",
            {
                "clientInfo": self.client_info,
                "account": self.account,
                "capabilities": capabilities,
                **self.initialize_params,
            },
            kind="initialize",
            timeout=timeout,
        )
        await self.send(
            channel, {"jsonrpc": "2.0", "method": "initialized", "params": {}}
        )
        return result

    async def close_channel(self, channel: str) -> None:
        try:
            await self.send(channel, None)
        except ConnectionError:
            return

    async def stop(
        self,
        grace: float = 15.0,
        *,
        signal_number: int = signal.SIGTERM,
        close_first: bool = False,
    ) -> int | None:
        """Stop the process group like a quitting client: a signal, then SIGKILL after ``grace``.

        ``close_first`` closes stdin and gives the server ``grace`` s to exit on its own first, so
        its exit handlers (and the probe's last records) run.
        """
        process = self.process
        if process is None:
            return None
        if close_first and process.returncode is None and process.stdin is not None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), grace)
            except TimeoutError:
                pass
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal_number)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), grace)
            except TimeoutError:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError("app server exited"))
        self._pending.clear()
        if self._reader is not None:
            self._reader.cancel()
        return process.returncode

    async def _read(self) -> None:
        process = self.process
        assert process is not None and process.stdout is not None
        async for line in process.stdout:
            self.stdout_bytes += len(line)
            try:
                frame = json.loads(line)
            except ValueError:
                continue
            channel = str(frame.get("channelId"))
            message = frame.get("message")
            if message is None:
                closed = self._closed.get(channel)
                if closed is not None:
                    closed.set()
                continue
            self._receive(channel, message, len(line))
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError("app server exited"))

    def _receive(self, channel: str, message: JsonObject, size: int) -> None:
        """Route one JSON-RPC message of ``channel``, ``size`` bytes on the wire."""
        if "id" in message and "method" not in message:
            future = self._pending.pop((channel, message["id"]), None)
            if future is not None and not future.done():
                future.set_result(message)
            return
        if "id" in message:
            task = asyncio.create_task(self._answer(channel, message))
            self._answers.add(task)
            task.add_done_callback(self._answers.discard)
            return
        method = str(message.get("method"))
        params = message.get("params") or {}
        if "method" in message:
            self.notifications[method] += 1
            self.notification_bytes[method] += size
        for handler in self.on_notification:
            handler(channel, method, params)

    async def _answer(self, channel: str, message: JsonObject) -> None:
        """Answer server-to-client calls: approve tool calls, refuse everything else.

        A failure to answer is logged and recorded in ``callback_failure``.
        """
        method = message.get("method")
        params = message.get("params") or {}
        try:
            if method == "callback/call":
                callback = params.get("callback") or {}
                await self.send(
                    channel,
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {
                            "callbackId": callback.get("callbackId"),
                            "accepted": True,
                        },
                    },
                )
                kind = (callback.get("detail") or {}).get("kind")
                if kind == "approval" and self.approve:
                    await self._send_callback_result(
                        channel,
                        callback,
                        {
                            "type": "approval",
                            "decision": {"type": "approve_for_session"},
                        },
                    )
                return
            await self.send(
                channel,
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {
                        "code": "method_not_found",
                        "message": f"the perf client does not answer {method}",
                    },
                },
            )
        except Exception as error:
            self.callback_failure = f"answering {method} failed: {error}"
            logger.warning("%s", self.callback_failure)

    async def _send_callback_result(
        self, channel: str, callback: JsonObject, output: JsonObject
    ) -> None:
        await self.request(
            channel,
            "callback/result",
            {
                "sessionId": callback.get("sessionId"),
                "result": {"callbackId": callback.get("callbackId"), "output": output},
            },
            kind="callback/result",
            timeout=60,
        )


async def gather_logged(
    *awaitables: Awaitable[object], on_error: Callable[[BaseException], None]
) -> None:
    """Run awaitables together; report their errors instead of cancelling the others."""
    for result in await asyncio.gather(*awaitables, return_exceptions=True):
        if isinstance(result, BaseException):
            on_error(result)
