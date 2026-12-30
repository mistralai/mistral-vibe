"""A session whose channel closes during a turn or manual compaction keeps
running, and a later resume on any channel of the process attaches to it.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
import fcntl
import inspect
import json
import logging
from pathlib import Path
import threading
import time
import tomllib
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

from git import Repo
import httpx
import pytest
import pytest_asyncio
import respx
import tomli_w

from tests.constants import (
    CHAT_COMPLETIONS_PATH,
    CONNECTORS_BOOTSTRAP_PATH,
    MISTRAL_BASE_URL,
)
from tests.stubs.mistral_responses import mistral_sse_payload
from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server._worktree_session import SessionWorktrees
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import RunningSessionStatus
from vibe.app_server.protocol import ServerRequest
from vibe.app_server.stdio import serve_stdio
from vibe.app_server.transport import (
    JsonRpcTransport,
    StdioJsonRpcTransport,
    memory_transport_pair,
)
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.git.worktree import ManagedWorktree, WorktreeRepository
from vibe.core.git.worktree.record import WorktreeRecoveryRecord
from vibe.core.trusted_folders import trusted_folders_manager

_QUESTION_CALL = {
    "id": "question-1",
    "index": 0,
    "function": {
        "name": "ask_user_question",
        "arguments": (
            '{"questions":[{"question":"Ship it?",'
            '"options":[{"label":"Yes"},{"label":"No"}]}]}'
        ),
    },
}

type Frame = dict[str, Any] | None


def _sse(
    content: str, tool_calls: list[dict[str, Any]] | None = None
) -> httpx.Response:
    return httpx.Response(
        200,
        stream=httpx.ByteStream(stream=mistral_sse_payload(content, tool_calls)),
        headers={"Content-Type": "text/event-stream"},
    )


_ORG_A = "5dd1788a-dd1b-43f5-b95c-aeb48676a276"
_ORG_B = "9a1f3c52-0b7e-4d6a-8f21-3c4d5e6f7a8b"
_WORKSPACE = "f8539dce-729c-4200-a52c-88208cebc654"


def _id_token(subject: str) -> str:
    def part(value: Mapping[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    claims = {"iss": "https://auth.mistral.ai", "aud": "desktop", "sub": subject}
    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature"


class _Multiplex:
    """Plays Desktop main over one multiplexed stream: requests per channel,
    and every frame the server sends, kept by channel.

    Each wait lasts until what it awaits arrives, however slow the server is,
    and fails at once when the server can no longer send it: the stream ended
    or ``server``, the task serving the other end, ended.
    """

    def __init__(self, transport: JsonRpcTransport, server: asyncio.Task[None]) -> None:
        self._transport = transport
        self._server = server
        self._next_id = 0
        self._answers: dict[tuple[str, int], dict[str, Any]] = {}
        self.received: dict[str, list[Frame]] = {}
        self._arrived = asyncio.Condition()
        # The token each channel lends; None answers ``transient``.
        self.lends: dict[str, str | None] = {}
        # Channels that lend an ID token, by the organization they name.
        self.id_token_orgs: dict[str, str] = {}
        self._reader = asyncio.create_task(self._read())
        self._server_end = asyncio.create_task(self._wake_when_done(server))

    async def _read(self) -> None:
        try:
            async for frame in self._transport.messages():
                channel = frame["channelId"]
                message = frame["message"]
                async with self._arrived:
                    self.received.setdefault(channel, []).append(message)
                    if message is not None and "method" not in message:
                        self._answers[channel, message.get("id")] = message
                    self._arrived.notify_all()
                if (
                    message is not None
                    and message.get("method") == "platformCredentials/resolve"
                ):
                    await self._lend(channel, message)
        finally:
            await self._wake()

    async def _wake_when_done(self, task: asyncio.Task[None]) -> None:
        await asyncio.wait({task})
        await self._wake()

    async def _wake(self) -> None:
        async with self._arrived:
            self._arrived.notify_all()

    def _gone(self) -> str | None:
        """Why the server can send nothing more, or None while it can."""
        if self._server.done():
            if self._server.cancelled():
                return "the server task was cancelled"
            error = self._server.exception()
            return (
                f"the server task ended ({error!r})"
                if error
                else "the server task ended"
            )
        if self._reader.done():
            error = None if self._reader.cancelled() else self._reader.exception()
            return (
                f"reading the stream failed ({error!r})"
                if error
                else "the stream closed"
            )
        return None

    def _check_running(self, what: str, operation: asyncio.Task[Any] | None) -> None:
        if operation is not None and operation.done():
            if operation.cancelled():
                raise AssertionError(f"No {what}: operation cancelled")
            raise AssertionError(
                f"No {what}: operation returned {operation.result()!r}"
            )
        if (gone := self._gone()) is not None:
            raise AssertionError(f"No {what}: {gone}")

    async def wait_for_frames(
        self, channel: str, what: str, ready: Callable[[], bool]
    ) -> None:
        async with self._arrived:
            while not ready():
                if None in self.received.get(channel, []):
                    raise AssertionError(f"No {what}: channel {channel} closed")
                self._check_running(f"{what} on channel {channel}", None)
                await self._arrived.wait()

    async def until(
        self, event: asyncio.Event, what: str, operation: asyncio.Task[Any]
    ) -> None:
        """The operation must reach the event, not finish or fail before it."""
        setting = asyncio.create_task(event.wait())
        try:
            await asyncio.wait(
                {setting, self._reader, self._server, operation},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not event.is_set():
                self._check_running(what, operation)
        finally:
            setting.cancel()
            await asyncio.gather(setting, return_exceptions=True)

    async def poll(
        self,
        check: Callable[[], bool | Awaitable[bool]],
        what: str,
        operation: asyncio.Task[Any] | None = None,
    ) -> None:
        """For state with no notification, e.g. a file lock or a model request."""
        while True:
            result = check()
            if inspect.isawaitable(result):
                result = await result
            if result:
                return
            self._check_running(what, operation)
            await asyncio.sleep(0.05)

    async def call(
        self, channel: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        self._next_id += 1
        key = (channel, self._next_id)
        await self._transport.send({
            "channelId": channel,
            "message": {
                "jsonrpc": "2.0",
                "id": self._next_id,
                "method": method,
                "params": params,
            },
        })
        await self.wait_for_frames(
            channel, f"answer to {method}", lambda: key in self._answers
        )
        return self._answers.pop(key)

    async def request(
        self, channel: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        message = await self.call(channel, method, params)
        assert "error" not in message, message
        return message["result"]

    async def _lend(self, channel: str, request: dict[str, Any]) -> None:
        token = self.lends.get(channel)
        result: dict[str, Any] = (
            {"status": "unavailable", "reason": "transient"}
            if token is None
            else {
                "status": "ready",
                "kind": "oauth_access_token",
                "token": token,
                "audience": request["params"]["audience"],
                "expiresAt": 2_000_000_000_000,
                "revision": f"{token}-revision",
            }
        )
        if token is not None and channel in self.id_token_orgs:
            result |= {
                "kind": "oidc_id_token",
                "token": _id_token(token),
                "organizationId": self.id_token_orgs[channel],
                "workspaceId": _WORKSPACE,
            }
        with suppress(Exception):
            await self._transport.send({
                "channelId": channel,
                "message": {"jsonrpc": "2.0", "id": request["id"], "result": result},
            })

    async def initialize(
        self,
        channel: str,
        callback_kinds: tuple[str, ...] = ("user_input",),
        *,
        account: str | None = None,
        lends: str | None = None,
        id_token_org: str | None = None,
        client_tools: dict[str, Any] | None = None,
        session_peers: bool = False,
    ) -> None:
        capabilities: dict[str, Any] = {
            "callbackKinds": list(callback_kinds),
            **(client_tools or {}),
        }
        if session_peers:
            capabilities["sessionPeers"] = True
        params: dict[str, Any] = {
            "clientInfo": {"name": "attach-test", "version": "1"},
            "capabilities": capabilities,
        }
        if account is not None:
            self.lends[channel] = lends
            capabilities["platformCredentials"] = {
                "version": 1,
                "kind": "oauth_access_token"
                if id_token_org is None
                else "oidc_id_token",
            }
            params["clientInfo"]["entrypoint"] = "desktop"
            params["account"] = {
                "organizationId": "org-1" if id_token_org is None else _ORG_A,
                "workspaceId": "ws-1" if id_token_org is None else _WORKSPACE,
                "userId": account,
            }
            if id_token_org is not None:
                self.id_token_orgs[channel] = id_token_org
        await self.request(channel, "initialize", params)
        await self._transport.send({
            "channelId": channel,
            "message": {"jsonrpc": "2.0", "method": "initialized", "params": {}},
        })

    async def accept(self, channel: str, call: dict[str, Any]) -> None:
        await self._transport.send({
            "channelId": channel,
            "message": {
                "jsonrpc": "2.0",
                "id": call["id"],
                "result": {"callbackId": call["params"]["callback"]["callbackId"]},
            },
        })

    async def close_channel(self, channel: str) -> None:
        await self._transport.send({"channelId": channel, "message": None})

    async def wait_for(
        self, channel: str, what: str, predicate: Callable[[Frame], bool]
    ) -> Frame:
        found: list[Frame] = []

        def ready() -> bool:
            for message in self.received.get(channel, []):
                if predicate(message):
                    found.append(message)
                    return True
            return False

        await self.wait_for_frames(channel, what, ready)
        return found[0]

    async def wait_for_method(self, channel: str, method: str) -> dict[str, Any]:
        message = await self.wait_for(
            channel,
            method,
            lambda frame: frame is not None and frame.get("method") == method,
        )
        assert message is not None
        return message

    def methods(self, channel: str) -> list[str]:
        return [
            message["method"]
            for message in self.received.get(channel, [])
            if message is not None and "method" in message
        ]

    async def aclose(self) -> None:
        await self._transport.close()
        self._reader.cancel()
        self._server_end.cancel()
        await asyncio.gather(self._reader, self._server_end, return_exceptions=True)


@pytest.fixture
def persistent_sessions(config_dir: Path, tmp_path: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"] = {
        "enabled": True,
        "save_dir": str(tmp_path / "sessions"),
    }
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture
def model(respx_mock: respx.MockRouter) -> respx.Route:
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(f"{MISTRAL_BASE_URL}/v1/users/me").mock(
        return_value=httpx.Response(401)
    )
    respx_mock.get("https://console.mistral.ai/api/vibe/whoami").mock(
        return_value=httpx.Response(401)
    )
    route = respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}")
    route.mock(side_effect=[_sse("", [_QUESTION_CALL]), _sse("Shipped")])
    return route


@pytest_asyncio.fixture
async def multiplex(
    persistent_sessions: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Multiplex]:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    peer, transport = memory_transport_pair()
    monkeypatch.setattr(
        StdioJsonRpcTransport, "from_standard_streams", lambda: transport
    )
    serving = asyncio.create_task(serve_stdio(multiplex=True))
    client = _Multiplex(peer, serving)
    try:
        yield client
    finally:
        await client.aclose()
        await serving


async def _start_waiting_on_a_question(
    multiplex: _Multiplex,
    channel: str,
    client_tools: dict[str, Any] | None = None,
    agent_config: dict[str, Any] | None = None,
) -> str:
    await multiplex.initialize(channel, client_tools=client_tools)
    started = await multiplex.request(
        channel,
        "session/start",
        {
            "agentConfig": {
                **(agent_config or {}),
                "enabledTools": ["ask_user_question"],
            }
        },
    )
    session_id = started["state"]["session"]["id"]
    await multiplex.request(
        channel,
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "ask me"}]},
    )
    await multiplex.accept(
        channel, await multiplex.wait_for_method(channel, "callback/call")
    )
    return session_id


async def _close(multiplex: _Multiplex, channel: str) -> None:
    await multiplex.close_channel(channel)
    await multiplex.wait_for(channel, "close", lambda frame: frame is None)


async def _answer_yes(
    multiplex: _Multiplex, channel: str, session_id: str, call: dict[str, Any]
) -> None:
    await multiplex.accept(channel, call)
    await multiplex.request(
        channel,
        "callback/result",
        {
            "sessionId": session_id,
            "result": {
                "callbackId": call["params"]["callback"]["callbackId"],
                "output": {
                    "type": "user_input",
                    "result": {"answers": [{"question": "Ship it?", "answer": "Yes"}]},
                },
            },
        },
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_turn_keeps_running_after_its_channel_closes(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    # Prepare: channel 1's turn waits on the user.
    session_id = await _start_waiting_on_a_question(multiplex, "1")

    # Do: channel 1 closes, then channel 2 resumes the session.
    await _close(multiplex, "1")
    assert _held(_lease(tmp_path, session_id))
    await multiplex.initialize("2")
    resumed = await multiplex.request("2", "session/resume", {"sessionId": session_id})

    # Assert: the same turn is still running, its question still open.
    assert resumed["state"]["session"]["id"] == session_id
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"
    await multiplex.wait_for_method("2", "turn/started")
    call = await multiplex.wait_for_method("2", "callback/call")
    await _answer_yes(multiplex, "2", session_id, call)
    await multiplex.wait_for_method("2", "turn/completed")


@asynccontextmanager
async def _park_while_compacting(
    multiplex: _Multiplex, model: respx.Route, session: dict[str, str]
) -> AsyncIterator[tuple[dict[str, Any], asyncio.Event]]:
    """Close channel 1 with the summary blocked until the test releases it."""
    started, release = asyncio.Event(), asyncio.Event()

    async def summary(_request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        return _sse("<summary>Saved context</summary>")

    calls_before_compact = model.call_count
    model.mock(side_effect=summary)
    request = asyncio.create_task(multiplex.call("1", "session/compact", session))
    try:
        await multiplex.until(started, "summary request", request)
        added = await multiplex.wait_for(
            "1",
            "compaction start",
            lambda frame: (
                frame is not None
                and frame.get("method") == "history/entryAdded"
                and frame["params"]["entry"].get("kind") == "compaction"
            ),
        )
        assert added is not None
        running = added["params"]["entry"]
        assert running["generationStatus"] == "in_progress"
        await _close(multiplex, "1")
        yield running, release
        assert model.call_count == calls_before_compact + 1  # No second summarizer.
    finally:
        release.set()
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


@asynccontextmanager
async def _resume_while_compacting(
    multiplex: _Multiplex, model: respx.Route, session: dict[str, str]
) -> AsyncIterator[dict[str, Any]]:
    async with _park_while_compacting(multiplex, model, session) as (running, release):
        checkpoint = running["id"]
        await multiplex.initialize("2")
        resumed = await multiplex.request("2", "session/resume", session)
        assert [
            entry
            for entry in resumed["state"]["history"]
            if entry.get("kind") == "compaction"
        ] == [running]
        yield resumed["state"]
        release.set()
        await multiplex.wait_for(
            "2",
            "compaction outcome",
            lambda frame: (
                frame is not None
                and frame.get("method") == "history/entryUpdated"
                and frame["params"]["entryId"] == checkpoint
            ),
        )
        read = await multiplex.request(
            "2", "session/read", session | {"history": {"limit": 5}}
        )
        assert [
            (entry["generationStatus"], entry["message"])
            for entry in read["state"]["history"]
            if entry["id"] == checkpoint
        ] == [("completed", "Context compacted")]


async def _completed_turn(multiplex: _Multiplex, model: respx.Route) -> dict[str, str]:
    await multiplex.initialize("1")
    opened = await multiplex.request("1", "session/start", {})
    session = {"sessionId": opened["state"]["session"]["id"]}
    model.mock(return_value=_sse("Hello"))
    await multiplex.request(
        "1", "turn/start", session | {"message": [{"type": "text", "text": "hi"}]}
    )
    await multiplex.wait_for_method("1", "turn/completed")
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("session_api", [True, False], ids=["session_api", "direct"])
async def test_manual_compaction_survives_its_desktop_channel(
    multiplex: _Multiplex,
    model: respx.Route,
    monkeypatch: pytest.MonkeyPatch,
    session_api: bool,
) -> None:
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", str(session_api).lower()
    )
    session = await _completed_turn(multiplex, model)
    async with _resume_while_compacting(multiplex, model, session) as resumed:
        assert resumed["session"]["id"] == session["sessionId"]


@pytest.mark.asyncio
async def test_attaching_with_an_attachments_folder_does_not_wait_for_compaction(
    multiplex: _Multiplex,
    model: respx.Route,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        VibeConfigSchema, "get_vision_fallback_model", lambda _self: None
    )
    session = await _completed_turn(multiplex, model)
    attachments = tmp_path_factory.mktemp("attachments")
    image = attachments / "pasted.png"
    image.write_bytes(_PNG)
    async with _park_while_compacting(multiplex, model, session) as (running, release):
        await multiplex.initialize("2")
        resumed = await multiplex.request(
            "2",
            "session/resume",
            session | {"agentConfig": {"workspaceRoots": [str(attachments)]}},
        )
        assert running in resumed["state"]["history"]
        release.set()
        await multiplex.wait_for(
            "2",
            "completed compaction checkpoint",
            lambda frame: (
                frame is not None
                and frame.get("method") == "history/entryUpdated"
                and frame["params"]["entryId"] == running["id"]
                and any(
                    patch["path"] == "/generationStatus"
                    and patch.get("value") == "completed"
                    for patch in frame["params"]["patch"]
                )
            ),
        )

    content = {"type": "image", "uri": image.as_uri(), "mediaType": "image/png"}
    params = session | {"entries": [{"role": "user", "content": [content]}]}
    model.mock(return_value=_sse("Received"))
    # The checkpoint update can arrive before the detached summary releases
    # the queue. Retry only an explicit busy refusal, never an accepted image.
    while "error" in (
        queued := await multiplex.call("2", "session/turn/enqueue", params)
    ):
        assert queued["error"]["code"] == "conflict", queued
        await asyncio.sleep(0.01)
    assert queued["result"]["queueItemId"]


@pytest.mark.asyncio
async def test_parked_compaction_refuses_delete_then_releases_its_lease(
    multiplex: _Multiplex, model: respx.Route, tmp_path: Path
) -> None:
    session = await _completed_turn(multiplex, model)
    lease = _lease(tmp_path, session["sessionId"])
    async with _park_while_compacting(multiplex, model, session) as (running, release):
        await multiplex.initialize("2")
        refused = await multiplex.call("2", "session/delete", session)
        assert refused["error"]["code"] == "conflict", refused
        assert _held(lease)

        # No channel reattaches until the parked job has finished and closed.
        release.set()
        await _released(lease, multiplex)
        resumed = await multiplex.request("2", "session/resume", session)
        assert [
            (entry["id"], entry["generationStatus"], entry["message"])
            for entry in resumed["state"]["history"]
            if entry.get("kind") == "compaction"
        ] == [(running["id"], "completed", "Context compacted")]


@pytest.mark.asyncio
async def test_parking_a_compacting_session_abandons_its_channels_queue_edit(
    multiplex: _Multiplex, model: respx.Route
) -> None:
    session = {"sessionId": await _start_waiting_on_a_question(multiplex, "1")}
    turn = await multiplex.wait_for_method("1", "turn/started")
    queued = await multiplex.request(
        "1",
        "session/turn/enqueue",
        session
        | {
            "entries": [
                {"role": "user", "content": [{"type": "text", "text": "keep me"}]}
            ]
        },
    )
    await multiplex.request(
        "1",
        "turn/interrupt",
        session | {"expectedTurnId": turn["params"]["turn"]["id"]},
    )
    await multiplex.wait_for_method("1", "turn/completed")
    edit = session | {"queueItemId": queued["queueItemId"]}
    await multiplex.request(
        "1", "session/turn/queue/edit/start", edit | {"editId": str(uuid4())}
    )

    original = (await multiplex.request("1", "session/turn/queue/read", session))[
        "queue"
    ]
    assert original["editing"] == {"queueItemId": queued["queueItemId"]}
    assert [item["id"] for item in original["items"]] == [queued["queueItemId"]]

    async with _resume_while_compacting(multiplex, model, session) as resumed:
        queue = resumed["turnQueue"]
        assert queue.get("editing") is None
        assert queue["paused"] is True
        assert queue["items"] == original["items"]

    settled = await multiplex.request("2", "session/turn/queue/read", session)
    assert settled["queue"] == queue
    await multiplex.request(
        "2", "session/turn/queue/edit/start", edit | {"editId": str(uuid4())}
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_parked_session_waiting_on_a_question_is_listed_as_blocked_on_it(
    multiplex: _Multiplex,
) -> None:
    # Prepare: channel 1's turn waits on the user, and is parked as the
    # channel closes (as a turn an earlier launch left is resumed).
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")

    # Do: channel 2 lists the sessions, then opens this one.
    await multiplex.initialize("2")
    listed = await multiplex.request("2", "session/list", {})
    resumed = await multiplex.request("2", "session/resume", {"sessionId": session_id})

    # Assert: the listing shows the wait on the question, as the open does.
    [row] = [session for session in listed["items"] if session["id"] == session_id]
    assert row["status"]["type"] == "blocked"
    assert row["status"]["reason"] == "user_input"
    assert row["status"] == resumed["state"]["session"]["status"]
    call = await multiplex.wait_for_method("2", "callback/call")
    await _answer_yes(multiplex, "2", session_id, call)
    await multiplex.wait_for_method("2", "turn/completed")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_idle_session_still_stops_when_its_channel_closes(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    # Prepare: a session with no turn.
    await multiplex.initialize("1")
    started = await multiplex.request("1", "session/start", {"agentConfig": {}})
    session_id = started["state"]["session"]["id"]

    # Do
    await _close(multiplex, "1")

    # Assert: its lease is released, as before.
    assert not _held(_lease(tmp_path, session_id))


@pytest.mark.asyncio
@pytest.mark.usefixtures("model", "persistent_sessions")
async def test_a_shared_server_stops_the_turn_of_a_client_that_disconnects(
    tmp_path: Path,
) -> None:
    """ADR 0023: unless its connection's keep-running switch is on, a client
    gone mid-turn has its session stopped as ``session/stop`` would, never
    parked (``test_background_sessions``).
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    services = ProcessServices.create()
    try:
        async with ChannelHost(
            services,
            additional_builtin_plugin_roots=(),
            transport_kind="local_socket",
            park_on_client_loss=False,
        ) as host:
            client_side, server_side = memory_transport_pair()

            async def serve() -> None:
                await host.serve(server_side, channel_id="1")

            client = AppServerClient(client_side, run_peer=serve)
            # Prepare: the client's turn waits on the user.
            await client.request(
                "initialize",
                {
                    "clientInfo": {"name": "shared-test", "version": "1"},
                    "capabilities": {"callbackKinds": ["user_input"]},
                },
            )
            await client.notify("initialized", {})
            started = await client.request(
                "session/start",
                {"agentConfig": {"enabledTools": ["ask_user_question"]}},
            )
            session_id = started["state"]["session"]["id"]
            await client.request(
                "turn/start",
                {
                    "sessionId": session_id,
                    "message": [{"type": "text", "text": "ask me"}],
                },
            )
            async for message in client.incoming():
                if isinstance(message, ServerRequest):
                    assert message.method == "callback/call"
                    params = cast(dict[str, Any], message.params)
                    callback = params["callback"]["callbackId"]
                    await client.respond(message.id, {"callbackId": callback})
                    break
            else:
                raise AssertionError("No callback/call: the stream closed")

            # Do: the client goes without session/stop.
            await client_side.close()

            # Assert: the session stopped; nothing keeps it running.
            await _released(_lease(tmp_path, session_id))
            assert services.open_sessions.parked_sessions() == {}
            await client.close()
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_parked_session_stops_once_its_turn_ends(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    # Prepare: channel 1's turn is parked, then channel 2 finishes it.
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")
    await multiplex.initialize("2")
    await multiplex.request("2", "session/resume", {"sessionId": session_id})
    call = await multiplex.wait_for_method("2", "callback/call")
    await _answer_yes(multiplex, "2", session_id, call)
    await multiplex.wait_for_method("2", "turn/completed")

    # Do
    await _close(multiplex, "2")

    # Assert: its lease is released, and a new channel opens it from the store.
    await _released(_lease(tmp_path, session_id), multiplex)
    await multiplex.initialize("3")
    resumed = await multiplex.request("3", "session/resume", {"sessionId": session_id})
    assert resumed["state"]["turns"][-1]["status"] == "completed"


def _lease(tmp_path: Path, session_id: str) -> Path:
    return tmp_path / "sessions" / "active" / f"{session_id}.lock"


async def _released(lock: Path, client: _Multiplex | None = None) -> None:
    if client is not None:
        await client.poll(lambda: not _held(lock), f"release of {lock.name}")
        return
    while _held(lock):
        await asyncio.sleep(0.05)


def _held(lock: Path) -> bool:
    if not lock.exists():
        return False
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


@pytest.fixture
def short_credential_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    from mistralai_vibe_local_harness.vibe import _completion, _credential_wait

    wait = _credential_wait.resolve_credential

    async def resolve(credentials: Any, *, wait_s: float, notices: Any) -> Any:
        del wait_s
        return await wait(credentials, wait_s=4.0, notices=notices)

    monkeypatch.setattr(_credential_wait, "_CHECK_S", 0.5)
    monkeypatch.setattr(_completion, "resolve_credential", resolve)


@pytest.fixture
def no_tenant_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)


@pytest.fixture
def signed_in_model(respx_mock: respx.MockRouter) -> respx.Route:
    respx_mock.get(url__regex=r".*").mock(return_value=httpx.Response(401))
    route = respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}")
    route.mock(side_effect=lambda _request: _sse("Shipped"))
    return route


async def _start_waiting_on_its_sign_in(
    multiplex: _Multiplex,
    channel: str,
    account: str,
    *,
    initialized: bool = False,
    agent_config: dict[str, Any] | None = None,
) -> str:
    """A turn whose model call waits: its own channel cannot lend yet."""
    if not initialized:
        await multiplex.initialize(channel, account=account, lends=None)
    started = await multiplex.request(
        channel, "session/start", {"agentConfig": agent_config or {}}
    )
    session_id = started["state"]["session"]["id"]
    await multiplex.request(
        channel,
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "ship"}]},
    )
    await multiplex.wait_for_method(channel, "turn/started")
    return session_id


def _bearers(route: respx.Route) -> list[str]:
    return [call.request.headers.get("Authorization", "") for call in route.calls]


async def _turn_status(multiplex: _Multiplex, channel: str, session_id: str) -> str:
    await multiplex.initialize(channel)
    resumed = await multiplex.request(
        channel, "session/resume", {"sessionId": session_id}
    )
    return resumed["state"]["turns"][-1]["status"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_parked_turn_borrows_its_account_s_sign_in_from_another_channel(
    multiplex: _Multiplex, signed_in_model: respx.Route, tmp_path: Path
) -> None:
    # Prepare: the catalogue channel of alice lends; her chat's turn waits.
    await multiplex.initialize("1", account="alice", lends="alice-token")
    session_id = await _start_waiting_on_its_sign_in(multiplex, "2", "alice")

    # Do: her chat closes.
    await _close(multiplex, "2")
    await _released(_lease(tmp_path, session_id), multiplex)

    # Assert: the turn called the model with the catalogue's sign-in and ended.
    assert set(_bearers(signed_in_model)) == {"Bearer alice-token"}
    assert await _turn_status(multiplex, "3", session_id) == "completed"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_parked_turn_with_no_channel_of_its_account_waits_then_fails(
    multiplex: _Multiplex, signed_in_model: respx.Route, tmp_path: Path
) -> None:
    # Prepare: only bob's channel lends; alice's chat's turn waits.
    await multiplex.initialize("1", account="bob", lends="bob-token")
    session_id = await _start_waiting_on_its_sign_in(multiplex, "2", "alice")

    # Do: her chat closes, and nothing of hers comes back within the wait.
    await _close(multiplex, "2")
    await _released(_lease(tmp_path, session_id), multiplex)

    # Assert: bob never lent to her; the turn failed without calling the model.
    assert signed_in_model.call_count == 0
    assert await _turn_status(multiplex, "3", session_id) == "failed"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.usefixtures("short_credential_wait", "no_tenant_override")
@pytest.mark.parametrize(("org", "called"), [(_ORG_A, True), (_ORG_B, False)])
async def test_a_parked_turn_borrows_an_id_token_only_for_its_organization(
    multiplex: _Multiplex,
    signed_in_model: respx.Route,
    tmp_path: Path,
    org: str,
    called: bool,
) -> None:
    # Prepare: a same-account channel lends an ID token naming ``org``.
    await multiplex.initialize("1", account="carol", lends="carol", id_token_org=org)
    await multiplex.initialize("2", account="carol", id_token_org=_ORG_A)
    session_id = await _start_waiting_on_its_sign_in(
        multiplex, "2", "carol", initialized=True
    )

    # Do: her chat closes.
    await _close(multiplex, "2")
    await _released(_lease(tmp_path, session_id), multiplex)

    # Assert: only a token of the account's organization reached the model.
    assert (signed_in_model.call_count > 0) is called


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_credential_wait")
async def test_another_account_s_channel_cannot_attach_a_parked_session(
    multiplex: _Multiplex,
) -> None:
    # Prepare: alice's chat closes while its turn waits.
    session_id = await _start_waiting_on_its_sign_in(multiplex, "1", "alice")
    await _close(multiplex, "1")

    # Do: bob's channel resumes it.
    await multiplex.initialize("2", account="bob", lends="bob-token")
    refused = await multiplex.call("2", "session/resume", {"sessionId": session_id})

    # Assert: refused; the turn would otherwise run on bob's sign-in.
    assert refused["error"]["code"] == "conflict"


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_parked_turn_goes_on_when_its_chat_reopens_in_time(
    multiplex: _Multiplex, signed_in_model: respx.Route
) -> None:
    # Prepare: alice's only channel closes while its turn waits.
    session_id = await _start_waiting_on_its_sign_in(multiplex, "1", "alice")
    await _close(multiplex, "1")

    # Do: her chat reopens within the wait, and lends.
    await multiplex.initialize("2", account="alice", lends="alice-token")
    resumed = await multiplex.request("2", "session/resume", {"sessionId": session_id})

    # Assert: the same turn calls the model with the new channel's sign-in.
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"
    await multiplex.wait_for_method("2", "turn/completed")
    assert set(_bearers(signed_in_model)) == {"Bearer alice-token"}


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.usefixtures("short_credential_wait", "signed_in_model")
async def test_a_parked_session_whose_failed_turn_left_a_queue_stops(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    # Prepare: alice's turn waits for her sign-in, with a follow-up queued.
    session_id = await _start_waiting_on_its_sign_in(multiplex, "1", "alice")
    await multiplex.request(
        "1",
        "session/turn/enqueue",
        {
            "sessionId": session_id,
            "entries": [
                {"role": "user", "content": [{"type": "text", "text": "then this"}]}
            ],
        },
    )

    # Do: her chat closes and no channel of hers lends within the wait.
    await _close(multiplex, "1")

    # Assert: the failed turn pauses the queue; the session stops all the same.
    await _released(_lease(tmp_path, session_id), multiplex)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_resuming_a_parked_session_to_interrupt_its_turn_ends_it(
    multiplex: _Multiplex,
) -> None:
    # Prepare: channel 1's turn waits on the user, then channel 1 closes.
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")

    # Do: channel 2 resumes it asking to end the turn left running.
    await multiplex.initialize("2")
    resumed = await multiplex.request(
        "2", "session/resume", {"sessionId": session_id, "interruptLeftTurn": True}
    )

    # Assert: the resume shows the turn ended as interrupted.
    assert resumed["state"]["session"]["status"]["type"] == "idle"
    assert resumed["state"]["activeCallbacks"] == []
    assert resumed["state"]["turns"][-1]["status"] == "interrupted"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_channel_attaching_a_parked_session_brings_its_own_roots(
    multiplex: _Multiplex,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No image description: the image reaches the session as Desktop's
    # default model gets it.
    monkeypatch.setattr(
        VibeConfigSchema, "get_vision_fallback_model", lambda _self: None
    )
    # Prepare: a session opened with one attachments folder parks; the next
    # client keeps its pasted images in another.
    project = tmp_path_factory.mktemp("project")
    first_attachments = tmp_path_factory.mktemp("first-attachments")
    attachments = tmp_path_factory.mktemp("attachments")
    image = attachments / "pasted.png"
    image.write_bytes(_PNG)
    session_id = await _start_waiting_on_a_question(
        multiplex,
        "1",
        agent_config={
            "cwd": str(project),
            "workspaceRoots": [str(project), str(first_attachments)],
        },
    )
    await _close(multiplex, "1")

    # Do: channel 2 attaches with its folder and sends the image.
    await multiplex.initialize("2")
    await multiplex.request(
        "2",
        "session/resume",
        {
            "sessionId": session_id,
            "agentConfig": {
                "cwd": str(project),
                "workspaceRoots": [str(project), str(attachments)],
            },
        },
    )
    queued = await multiplex.call(
        "2",
        "session/turn/enqueue",
        {
            "sessionId": session_id,
            "entries": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "uri": image.as_uri(),
                            "mediaType": "image/png",
                        }
                    ],
                }
            ],
        },
    )

    # Assert
    assert "error" not in queued, queued


_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_channel_with_a_session_cannot_attach_a_parked_one(
    multiplex: _Multiplex,
) -> None:
    # Prepare: a parked session, and channel 2 with a session of its own.
    parked_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")
    await multiplex.initialize("2")
    await multiplex.request("2", "session/start", {"agentConfig": {}})

    # Do
    refused = await multiplex.call("2", "session/resume", {"sessionId": parked_id})

    # Assert: refused, and the session stays parked for a free channel.
    assert refused["error"]["code"] == "conflict"
    await multiplex.initialize("3")
    resumed = await multiplex.request("3", "session/resume", {"sessionId": parked_id})
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"


@pytest.mark.asyncio
async def test_a_turn_that_ended_before_its_interrupt_still_attaches() -> None:
    from vibe.app_server._parked_sessions import interrupt_running_turn
    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server.protocol import ProtocolErrorCode

    class _EndedTurn:
        session_id = "s"

        async def read(self, params: object) -> object:
            return SimpleNamespace(
                state=SimpleNamespace(
                    session=SimpleNamespace(
                        status=RunningSessionStatus(active_turn_id="turn-1")
                    )
                )
            )

        async def interrupt_turn(self, params: object) -> object:
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT, "The turn already ended"
            )

    await interrupt_running_turn(cast(Any, _EndedTurn()))


@pytest.mark.asyncio
async def test_an_interrupt_that_fails_for_another_reason_fails_the_attach() -> None:
    from vibe.app_server._parked_sessions import interrupt_running_turn
    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server.protocol import ProtocolErrorCode

    class _Unreachable:
        session_id = "s"

        async def read(self, params: object) -> object:
            return SimpleNamespace(
                state=SimpleNamespace(
                    session=SimpleNamespace(
                        status=RunningSessionStatus(active_turn_id="turn-1")
                    )
                )
            )

        async def interrupt_turn(self, params: object) -> object:
            raise SessionBackendError(ProtocolErrorCode.INTERNAL_ERROR, "store down")

    with pytest.raises(SessionBackendError):
        await interrupt_running_turn(cast(Any, _Unreachable()))


@pytest.mark.asyncio
async def test_an_interrupt_settles_once_its_turn_ends_not_the_queue_after_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from vibe.app_server._parked_sessions import interrupt_running_turn

    class _QueuedFollowUp:
        session_id = "s"
        has_turn_work = True

        def __init__(self) -> None:
            self.status: object = RunningSessionStatus(active_turn_id="turn-1")

        async def read(self, params: object) -> object:
            return SimpleNamespace(
                state=SimpleNamespace(session=SimpleNamespace(status=self.status))
            )

        async def interrupt_turn(self, params: object) -> object:
            self.status = RunningSessionStatus(active_turn_id="turn-2")
            return SimpleNamespace(after_response=None)

    session = _QueuedFollowUp()

    with caplog.at_level(logging.WARNING, logger="vibe.app_server._parked_sessions"):
        await interrupt_running_turn(cast(Any, session))

    # Waiting on the queued turn would end only at its bound, as unsettled.
    assert not [r for r in caplog.records if "did not settle" in r.getMessage()]


class _IdleRootWithASubagentTurn:
    session_id = "s"
    has_turn_work = False
    has_tree_turn_work = True


@pytest.mark.parametrize(("server_resumed", "kept"), [(False, False), (True, True)])
def test_only_a_session_the_server_resumed_is_kept_for_its_subagent_turn(
    server_resumed: bool, kept: bool
) -> None:
    """*Prepare*: An idle root whose subagent has a turn to carry on.
    *Do*: Ask whether its parked channel keeps it running and runs a turn,
        when a client closed its own channel and when the server resumed it.
    *Assert*: Only the server's own resume keeps it running, and neither
        reads as running a turn of its own, which a stop could interrupt.
    """
    from vibe.app_server._parked_sessions import ParkedChannel

    # Prepare
    server = SimpleNamespace(_root=_IdleRootWithASubagentTurn())

    # Do
    parked = ParkedChannel(cast(Any, server), server_resumed=server_resumed)

    # Assert
    assert parked.keeps_running() is kept
    assert parked.runs_turn() is False


@pytest.mark.asyncio
async def test_a_delete_stops_a_session_kept_only_for_its_subagent_turn() -> None:
    """*Prepare*: A session the server resumed, parked while its idle root's
        subagent has a turn to carry on.
    *Do*: Close it for a delete.
    *Assert*: The delete stops it rather than leaving it running.
    """
    from vibe.app_server._parked_sessions import ParkedChannel, close_parked_for_delete

    # Prepare
    parked = ParkedChannel(
        cast(Any, SimpleNamespace(_root=_IdleRootWithASubagentTurn())),
        server_resumed=True,
    )
    left_running: list[bool] = []

    class _OpenSessions:
        async def stop_parked(
            self, session_id: str, *, unless: Callable[[Any], bool]
        ) -> None:
            left_running.append(unless(parked))

    # Do
    await close_parked_for_delete(cast(Any, _OpenSessions()), "s")

    # Assert
    assert left_running == [False]


@pytest.mark.asyncio
async def test_a_session_kept_for_its_subagent_turn_is_not_closed_for_other_tools() -> (
    None
):
    """*Prepare*: A session the server resumed, kept open while its idle
        root's subagent has a turn to carry on.
    *Do*: A client declaring other tools opens it, which closes a session
        kept only for its loops between their turns.
    *Assert*: It is not closed, so its subagent keeps running.
    """
    from vibe.app_server._parked_sessions import ParkedChannel, _closed_if_idle

    # Prepare
    parked = ParkedChannel(
        cast(Any, SimpleNamespace(_root=_IdleRootWithASubagentTurn())),
        server_resumed=True,
    )
    stopped: list[str] = []

    class _OpenSessions:
        async def stop_parked(self, session_id: str, **_kwargs: Any) -> None:
            stopped.append(session_id)

    # Do
    closed = await _closed_if_idle(cast(Any, _OpenSessions()), "s", parked)

    # Assert
    assert closed is False
    assert stopped == []


def _browser_tools(tmp_path: Path, *names: str) -> dict[str, Any]:
    plugin = tmp_path / "browser"
    plugin.mkdir(exist_ok=True)
    (plugin / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "browser",
            "version": "1.0.0",
            "extensions": {"ai.mistral.vibe": {"schemaVersion": 1}},
        })
    )
    return {
        "clientTools": ["tools/call"],
        "agentPlugins": [{"name": "browser", "root": str(plugin)}],
        "clientToolDefinitions": [
            {
                "namespace": "browser",
                "name": name,
                "description": f"Browser {name}",
                "inputSchema": {"type": "object"},
                "outputSchema": {"type": "object"},
            }
            for name in names or ("echo",)
        ],
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_channel_that_cannot_answer_its_open_callback_leaves_it_parked(
    multiplex: _Multiplex,
) -> None:
    # Prepare: a parked session waiting on a question.
    parked_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")

    # Do: a channel that answers no question resumes it.
    await multiplex.initialize("2", callback_kinds=())
    refused = await multiplex.call("2", "session/resume", {"sessionId": parked_id})

    # Assert: refused, and a channel that can answer still attaches it.
    assert refused["error"]["code"] == "invalid_params"
    await multiplex.initialize("3")
    resumed = await multiplex.request("3", "session/resume", {"sessionId": parked_id})
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_interrupting_attach_its_client_cannot_answer_leaves_it_parked(
    multiplex: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _parked_sessions

    # Prepare: a parked session waiting on a question; its interrupt never lands.
    parked_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")

    async def unsettled(root: Any) -> None:
        return None

    monkeypatch.setattr(_parked_sessions, "interrupt_running_turn", unsettled)

    # Do: a channel that answers no question resumes it to interrupt it.
    await multiplex.initialize("2", callback_kinds=())
    refused = await multiplex.call(
        "2", "session/resume", {"sessionId": parked_id, "interruptLeftTurn": True}
    )
    monkeypatch.undo()

    # Assert: refused, and a channel that can answer still attaches it.
    assert refused["error"]["code"] == "invalid_params"
    await multiplex.initialize("3")
    resumed = await multiplex.request("3", "session/resume", {"sessionId": parked_id})
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_two_attaches_racing_through_their_checks_attach_it_once(
    multiplex: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server.server import AppServer

    # Prepare: a parked session; the first attach's check is held.
    parked_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")
    checking = asyncio.Event()
    release = asyncio.Event()
    check = AppServer._validate_open_callback_capabilities
    held: list[bool] = []

    async def held_once(self: Any, method: str, root: Any = None) -> None:
        if not held:
            held.append(True)
            checking.set()
            await release.wait()
        await check(self, method, root)

    monkeypatch.setattr(AppServer, "_validate_open_callback_capabilities", held_once)
    await multiplex.initialize("2")
    await multiplex.initialize("3")

    # Do: channel 2 is inside its check while channel 3 attaches.
    first = asyncio.create_task(
        multiplex.call("2", "session/resume", {"sessionId": parked_id})
    )
    try:
        await multiplex.until(checking, "held attach check", first)
        won = await multiplex.call("3", "session/resume", {"sessionId": parked_id})
    finally:
        release.set()
    lost = await first

    # Assert: channel 3 holds the running session; channel 2 finds it taken.
    assert won["result"]["state"]["turns"][-1]["status"] == "in_progress"
    assert lost["error"]["code"] == "conflict", lost


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_channel_declaring_more_client_tools_answers_a_parked_question(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    # Prepare: a parked turn waits on the user; its channel declared one
    # browser tool, as Desktop's does before its feature flags are read.
    parked_id = await _start_waiting_on_a_question(
        multiplex, "1", client_tools=_browser_tools(tmp_path, "open")
    )
    await _close(multiplex, "1")

    # Do: a channel declaring more browser tools resumes it and answers.
    await multiplex.initialize(
        "2", client_tools=_browser_tools(tmp_path, "open", "read")
    )
    resumed = await multiplex.call("2", "session/resume", {"sessionId": parked_id})
    assert "error" not in resumed, resumed
    call = await multiplex.wait_for_method("2", "callback/call")
    await _answer_yes(multiplex, "2", parked_id, call)

    # Assert: the same turn takes the answer and completes.
    assert resumed["result"]["state"]["turns"][-1]["status"] == "in_progress"
    await multiplex.wait_for_method("2", "turn/completed")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_channel_declaring_fewer_client_tools_answers_a_parked_question(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    # Prepare: a parked turn waits on the user; its channel declared browser
    # tools.
    parked_id = await _start_waiting_on_a_question(
        multiplex, "1", client_tools=_browser_tools(tmp_path, "open", "read")
    )
    await _close(multiplex, "1")

    # Do: a channel declaring fewer resumes it and answers.
    await multiplex.initialize("2", client_tools=_browser_tools(tmp_path, "open"))
    resumed = await multiplex.call("2", "session/resume", {"sessionId": parked_id})
    assert "error" not in resumed, resumed
    call = await multiplex.wait_for_method("2", "callback/call")
    await _answer_yes(multiplex, "2", parked_id, call)

    # Assert
    assert resumed["result"]["state"]["turns"][-1]["status"] == "in_progress"
    await multiplex.wait_for_method("2", "turn/completed")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_channel_without_the_session_s_client_requests_attaches_it(
    multiplex: _Multiplex,
) -> None:
    # Prepare: a parked session whose client answered file reads.
    parked_id = await _start_waiting_on_a_question(
        multiplex, "1", client_tools={"clientTools": ["filesystem/read"]}
    )
    await _close(multiplex, "1")

    # Do: a channel that does not answer them resumes it.
    await multiplex.initialize("2")
    resumed = await multiplex.request("2", "session/resume", {"sessionId": parked_id})

    # Assert: the app server never asks a client for them, so nothing refuses it.
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_attached_session_no_longer_counts_its_client_as_lost(
    multiplex: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server._open_sessions import OpenSessions

    parked: dict[str, Any] = {}
    park = OpenSessions.park

    def spy(self: OpenSessions, session_id: str, session: Any) -> None:
        parked[session_id] = session
        park(self, session_id, session)

    monkeypatch.setattr(OpenSessions, "park", spy)

    # Prepare: channel 1's client is lost mid-turn.
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")
    host = parked[session_id].server._session_backend_host
    host.mark_client_disconnected()

    # Do: channel 2 attaches it.
    await multiplex.initialize("2")
    await multiplex.request("2", "session/resume", {"sessionId": session_id})

    # Assert: a later stop reports the session closed normally, not as lost.
    assert [adapter._client_disconnected for adapter in host._adapters.values()] == [
        False
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_failed_interrupt_on_attach_leaves_the_session_parked(
    multiplex: _Multiplex,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    from vibe.app_server import _parked_sessions

    # Prepare: a parked session, and an interrupt that fails.
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")

    async def fail(root: Any) -> None:
        raise RuntimeError("read failed")

    # Do: a resume naming a root and asking for the interrupt fails.
    await multiplex.initialize("2")
    with monkeypatch.context() as failing:
        failing.setattr(_parked_sessions, "interrupt_running_turn", fail)
        failed = await multiplex.call(
            "2",
            "session/resume",
            {
                "sessionId": session_id,
                "interruptLeftTurn": True,
                "agentConfig": {
                    "workspaceRoots": [str(tmp_path_factory.mktemp("refused"))]
                },
            },
        )
    assert "error" in failed

    # Assert: the session is still parked; a plain resume attaches it.
    await multiplex.initialize("3")
    resumed = await multiplex.request("3", "session/resume", {"sessionId": session_id})
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_attaching_to_a_parked_session_records_no_open_options(
    multiplex: _Multiplex,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    # Prepare: a parked session, and a spy on open-options recording.
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")

    recorded: list[Any] = []
    record = UnifiedHarnessBackendAdapter.record_open_options

    def spy(self: Any, options: Any) -> None:
        recorded.append(options)
        record(self, options)

    monkeypatch.setattr(UnifiedHarnessBackendAdapter, "record_open_options", spy)

    # Do: a client attaches naming a cwd and folders.
    attachments = str(tmp_path_factory.mktemp("attachments"))
    cwd = str(tmp_path_factory.mktemp("client"))
    await multiplex.initialize("2")
    resumed = await multiplex.request(
        "2",
        "session/resume",
        {
            "sessionId": session_id,
            "agentConfig": {"cwd": cwd, "workspaceRoots": [cwd, attachments]},
        },
    )

    # Assert: the attach succeeds without recording the client's open options.
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"
    assert recorded == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
@pytest.mark.parametrize("interrupt_left_turn", [False, True])
async def test_a_failed_widening_on_attach_leaves_the_turn_running(
    multiplex: _Multiplex,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    interrupt_left_turn: bool,
) -> None:
    # Prepare: a parked session, and a widening that fails.
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")

    async def fail(_self: Any, _options: Any) -> None:
        raise RuntimeError("widening failed")

    monkeypatch.setattr(UnifiedHarnessBackendAdapter, "widen_for_client", fail)

    # Do: a resume naming a root fails.
    await multiplex.initialize("2")
    failed = await multiplex.call(
        "2",
        "session/resume",
        {
            "sessionId": session_id,
            "interruptLeftTurn": interrupt_left_turn,
            "agentConfig": {
                "workspaceRoots": [str(tmp_path_factory.mktemp("attachments"))]
            },
        },
    )
    assert "error" in failed
    monkeypatch.undo()

    # Assert: the session is still parked with its turn running.
    await multiplex.initialize("3")
    resumed = await multiplex.request("3", "session/resume", {"sessionId": session_id})
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_resume_waiting_on_a_failed_attach_attaches_the_session(
    multiplex: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _parked_sessions
    from vibe.app_server._open_sessions import OpenSessions

    # Fail the first attach only when the other resume is waiting on it.
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")
    interrupting = asyncio.Event()
    waiting = asyncio.Event()
    wait_stopped = OpenSessions.wait_stopped

    async def observe_wait(self: OpenSessions, target: str) -> None:
        if target == session_id:
            waiting.set()
        await wait_stopped(self, target)

    monkeypatch.setattr(OpenSessions, "wait_stopped", observe_wait)

    async def fail_later(root: Any) -> None:
        interrupting.set()
        await waiting.wait()
        raise RuntimeError("read failed")

    monkeypatch.setattr(_parked_sessions, "interrupt_running_turn", fail_later)
    await multiplex.initialize("2")
    await multiplex.initialize("3")

    # Do: channel 3 resumes while channel 2's attach is failing.
    failing = asyncio.create_task(
        multiplex.call(
            "2", "session/resume", {"sessionId": session_id, "interruptLeftTurn": True}
        )
    )
    try:
        await multiplex.until(interrupting, "interrupt of the left turn", failing)
        second = asyncio.create_task(
            multiplex.request("3", "session/resume", {"sessionId": session_id})
        )
        await multiplex.until(waiting, "resume waiting on attach", second)
    finally:
        waiting.set()
    resumed = await second

    # Assert: channel 3 attached the running session.
    assert "error" in await failing
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.usefixtures("model")
async def test_a_lease_watch_keeps_reporting_after_its_channel_attaches(
    multiplex: _Multiplex,
) -> None:
    # Prepare: channel 1's turn is parked; channel 2 watches leases.
    parked_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")
    await multiplex.initialize("2")
    await multiplex.request("2", "session/lease/subscribe", {})

    # Do: channel 2 attaches the parked session, then another session starts.
    await multiplex.request("2", "session/resume", {"sessionId": parked_id})
    await multiplex.initialize("3")
    started = await multiplex.request("3", "session/start", {"agentConfig": {}})
    other_id = started["state"]["session"]["id"]

    # Assert: channel 2 still hears of the new session's lease.
    await multiplex.wait_for(
        "2",
        "lease update for the new session",
        lambda frame: (
            frame is not None
            and frame.get("method") == "session/lease/updated"
            and frame["params"]["sessionId"] == other_id
        ),
    )


@pytest.fixture
def app_server_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sessions on the Session API path, where the app server owns the queue."""
    monkeypatch.setenv("VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", "true")


async def _enqueue(
    multiplex: _Multiplex, channel: str, session_id: str, text: str
) -> None:
    await multiplex.request(
        channel,
        "session/turn/enqueue",
        {
            "sessionId": session_id,
            "entries": [{"role": "user", "content": [{"type": "text", "text": text}]}],
        },
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("app_server_queue")
async def test_a_parked_session_runs_its_queued_prompts_then_stops(
    multiplex: _Multiplex, respx_mock: respx.MockRouter, tmp_path: Path
) -> None:
    """*Prepare*: A turn waits on a question, with two prompts queued behind it.
    *Do*: The channel closes; another channel answers the question.
    *Assert*: The parked session runs both prompts with no channel, in order,
    then stops and releases its lease.
    """
    # Prepare
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(url__regex=r".*").mock(return_value=httpx.Response(401))
    prompts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content).get("messages", [])
        last = messages[-1] if messages else {}
        prompts.append(json.dumps(last.get("content")))
        if len(prompts) == 1:
            return _sse("", [_QUESTION_CALL])
        return _sse("done")

    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=respond
    )
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _enqueue(multiplex, "1", session_id, "first queued")
    await _enqueue(multiplex, "1", session_id, "second queued")

    # Do
    await _close(multiplex, "1")
    assert _held(_lease(tmp_path, session_id))
    await multiplex.initialize("2")
    await multiplex.request("2", "session/resume", {"sessionId": session_id})
    call = await multiplex.wait_for_method("2", "callback/call")
    await _answer_yes(multiplex, "2", session_id, call)
    await multiplex.wait_for_method("2", "turn/completed")
    await _close(multiplex, "2")

    # Assert
    await _released(_lease(tmp_path, session_id), multiplex)
    queued = [prompt for prompt in prompts if "queued" in prompt]
    assert len(queued) == 2
    assert "first queued" in queued[0]
    assert "second queued" in queued[1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("app_server_queue", "model")
async def test_a_session_whose_queue_is_paused_stops_when_its_channel_closes(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    """*Prepare*: A turn waits on a question with a prompt queued, and the user
    interrupts it, which pauses the queue.
    *Do*: The channel closes.
    *Assert*: The session stops: a paused queue waits for the user, not for a
    turn, so it does not keep the session open.
    """
    # Prepare
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _enqueue(multiplex, "1", session_id, "later")
    started = await multiplex.wait_for_method("1", "turn/started")
    await multiplex.request(
        "1",
        "turn/interrupt",
        {"sessionId": session_id, "expectedTurnId": started["params"]["turn"]["id"]},
    )
    await multiplex.wait_for_method("1", "turn/completed")

    # Do
    await _close(multiplex, "1")

    # Assert
    await _released(_lease(tmp_path, session_id), multiplex)


@pytest.mark.asyncio
async def test_session_api_reopen_preserves_projected_queue_item_id_from_direct_path(
    multiplex: _Multiplex,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """*Prepare*: A session opened on the direct path runs a queued prompt
    (tagging ``queueItemId`` in the local runtime's ``vibe.turn_details``),
    then closes.
    *Do*: Reopen the session on the Session API path.
    *Assert*: The reopened session keeps the projected ``queueItemId`` instead
    of overwriting it with ``None``.
    """
    # Prepare
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(url__regex=r".*").mock(return_value=httpx.Response(401))
    turn_count = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal turn_count
        turn_count += 1
        if turn_count == 1:
            return _sse("", [_QUESTION_CALL])
        return _sse("done")

    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=respond
    )
    monkeypatch.setenv("VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", "false")
    await multiplex.initialize("1")
    started = await multiplex.request(
        "1", "session/start", {"agentConfig": {"enabledTools": ["ask_user_question"]}}
    )
    session_id = started["state"]["session"]["id"]
    await multiplex.request(
        "1",
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "ask me"}]},
    )
    call = await multiplex.wait_for_method("1", "callback/call")
    enqueued = await multiplex.request(
        "1",
        "session/turn/enqueue",
        {
            "sessionId": session_id,
            "entries": [
                {"role": "user", "content": [{"type": "text", "text": "queued"}]}
            ],
        },
    )
    queued_id = enqueued["queueItemId"]
    await _answer_yes(multiplex, "1", session_id, call)
    # Wait for both the first turn and the queued turn to complete.
    await multiplex.wait_for_method("1", "turn/completed")
    await multiplex.wait_for_method("1", "turn/completed")
    await _close(multiplex, "1")
    await _released(_lease(tmp_path, session_id), multiplex)

    # Do
    monkeypatch.setenv("VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", "true")
    await multiplex.initialize("2")
    resumed = await multiplex.request("2", "session/resume", {"sessionId": session_id})

    # Assert
    queue_ids = [
        turn.get("queueItemId")
        for turn in resumed["state"].get("turns") or []
        if turn.get("queueItemId") is not None
    ]
    assert queue_ids == [queued_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_does_not_grant_resume_while_a_running_session_is_being_deleted(
    multiplex: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A running session on channel 1, whose delete is held at the
        Host, and a second channel.
    *Do*: Close channel 1 while the delete is held, then resume the session on
        channel 2.
    *Assert*: The resume is refused: a root being deleted is not parked.
    """
    from mistralai_vibe_local_harness.vibe._session_api_transport import (
        LocalSessionApiHost,
    )
    from vibe.app_server.server import AppServer

    # Prepare
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await multiplex.initialize("2")
    close_started = asyncio.Event()
    park_running = AppServer._park_running_session

    async def observe_close(server: AppServer) -> bool:
        try:
            return await park_running(server)
        finally:
            close_started.set()

    monkeypatch.setattr(AppServer, "_park_running_session", observe_close)
    deleting = asyncio.Event()
    allow_delete = asyncio.Event()
    request = LocalSessionApiHost.request

    async def delayed_delete(
        self: LocalSessionApiHost, method: str, params: Any, result_type: Any
    ) -> Any:
        if method == "app_server/catalog/delete":
            deleting.set()
            await allow_delete.wait()
        return await request(self, method, params, result_type)

    monkeypatch.setattr(LocalSessionApiHost, "request", delayed_delete)
    pending = asyncio.create_task(
        multiplex.call("1", "session/delete", {"sessionId": session_id})
    )
    closing: asyncio.Task[None] | None = None
    try:
        await multiplex.until(deleting, "held delete", pending)

        # Do
        closing = asyncio.create_task(_close(multiplex, "1"))
        await multiplex.until(close_started, "close of channel 1", closing)
        answer = await multiplex.call("2", "session/resume", {"sessionId": session_id})

        # Assert
        assert answer["error"]["code"] == "conflict", answer
        assert answer["error"]["data"]["harnessCode"] == "session_busy", answer
    finally:
        allow_delete.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_running_session_is_parked_while_another_session_is_being_deleted(
    multiplex: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A running session on channel 1, which is deleting another
        session, held at the Host, and a second channel.
    *Do*: Close channel 1 while the delete is held, then resume the running
        session on channel 2.
    *Assert*: The same turn is still running: only the root being deleted is
        not parked.
    """
    from mistralai_vibe_local_harness.vibe._session_api_transport import (
        LocalSessionApiHost,
    )
    from vibe.app_server.server import AppServer

    # Prepare
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await multiplex.initialize("2")
    close_started = asyncio.Event()
    park_running = AppServer._park_running_session

    async def observe_close(server: AppServer) -> bool:
        try:
            return await park_running(server)
        finally:
            close_started.set()

    monkeypatch.setattr(AppServer, "_park_running_session", observe_close)
    deleting = asyncio.Event()
    allow_delete = asyncio.Event()
    request = LocalSessionApiHost.request

    async def delayed_delete(
        self: LocalSessionApiHost, method: str, params: Any, result_type: Any
    ) -> Any:
        if method == "app_server/catalog/delete":
            deleting.set()
            await allow_delete.wait()
        return await request(self, method, params, result_type)

    monkeypatch.setattr(LocalSessionApiHost, "request", delayed_delete)
    pending = asyncio.create_task(
        multiplex.call("1", "session/delete", {"sessionId": "another-session"})
    )
    closing: asyncio.Task[None] | None = None
    try:
        await multiplex.until(deleting, "held delete", pending)

        # Do
        closing = asyncio.create_task(_close(multiplex, "1"))
        await multiplex.until(close_started, "close of channel 1", closing)
        resumed = await multiplex.request(
            "2", "session/resume", {"sessionId": session_id}
        )

        # Assert
        assert resumed["state"]["session"]["id"] == session_id
        assert resumed["state"]["turns"][-1]["status"] == "in_progress"
    finally:
        allow_delete.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_busy_resume_names_the_process_holding_the_session(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    """*Prepare*: A stored session another process holds open.
    *Do*: Resume it.
    *Assert*: The conflict names the holder's process, so a client with a
        channel to that process can open the session there.
    """
    from mistralai_vibe_local_harness.vibe._storage import SessionLease

    # Prepare
    await multiplex.initialize("1")
    started = await multiplex.request("1", "session/start", {})
    session_id = started["state"]["session"]["id"]
    await _close(multiplex, "1")
    lease = SessionLease(tmp_path / "sessions", session_id).acquire()
    lease.diagnostic_path.write_text(json.dumps({"process_id": 424242}))

    # Do
    try:
        await multiplex.initialize("2")
        answer = await multiplex.call("2", "session/resume", {"sessionId": session_id})
    finally:
        lease.release()

    # Assert
    assert answer["error"]["code"] == "conflict", answer
    assert answer["error"]["data"] == {
        "harnessCode": "session_busy",
        "details": {"session_id": session_id, "process_id": 424242},
    }


async def _is_unseen(multiplex: _Multiplex, channel: str, session_id: str) -> bool:
    listed = await multiplex.request(
        channel, "session/list", {"sessionIds": [session_id]}
    )
    (item,) = listed["items"]
    return item.get("isUnseen", False)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_client_marks_a_parked_session_seen(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    """*Prepare*: A session parked mid-turn on its question, so unseen.
    *Do*: Another channel marks it seen.
    *Assert*: The process holding it stores the mark, rather than refusing it
        for the lease it holds itself.
    """
    # Prepare
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")
    await multiplex.initialize("2")
    assert await _is_unseen(multiplex, "2", session_id)

    # Do
    answer = await multiplex.call("2", "session/markAsSeen", {"sessionId": session_id})

    # Assert
    assert "error" not in answer, answer
    assert not await _is_unseen(multiplex, "2", session_id)
    meta = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    assert json.loads(meta.read_text(encoding="utf-8"))["seen_at"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_client_marks_a_parked_session_unseen(multiplex: _Multiplex) -> None:
    # Prepare: a parked session the user has seen.
    session_id = await _start_waiting_on_a_question(multiplex, "1")
    await _close(multiplex, "1")
    await multiplex.initialize("2")
    await multiplex.request("2", "session/markAsSeen", {"sessionId": session_id})

    # Do
    answer = await multiplex.call(
        "2", "session/markAsUnseen", {"sessionId": session_id}
    )

    # Assert
    assert "error" not in answer, answer
    assert await _is_unseen(multiplex, "2", session_id)


# Sessions reaching each other: the server delivers and answers itself, for a
# sender with no client attached too, and asks the client nothing.

_ORCHESTRATE = "orchestrate"


class _PeerModel:
    """The sender's turn (its user message is ``_ORCHESTRATE``) calls one tool
    per model call, then ends; every other session's turn answers at once.
    """

    def __init__(self, route: respx.Route) -> None:
        self.route = route
        self.calls: list[dict[str, Any]] = []
        route.mock(side_effect=self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        users = [m for m in messages if m["role"] == "user"]
        if not users or _ORCHESTRATE not in str(users[0]["content"]):
            return _sse("Got it")
        done = sum(1 for m in messages if m["role"] == "tool")
        if done >= len(self.calls):
            return _sse("Done")
        call = self.calls[done]
        return _sse(
            "",
            [
                {
                    "id": f"call-{done}",
                    "index": 0,
                    "function": {
                        "name": call["name"],
                        "arguments": json.dumps(call["arguments"]),
                    },
                }
            ],
        )

    def tool_results(self) -> list[Any]:
        for call in reversed(self.route.calls):
            messages = json.loads(call.request.content)["messages"]
            users = [m for m in messages if m["role"] == "user"]
            if users and _ORCHESTRATE in str(users[0]["content"]):
                return [
                    json.loads(m["content"]) for m in messages if m["role"] == "tool"
                ]
        return []

    def received(self, text: str) -> bool:
        return any(
            text in str(m.get("content"))
            for call in self.route.calls
            for m in json.loads(call.request.content)["messages"]
            if m["role"] == "user" and _ORCHESTRATE not in str(m.get("content"))
        )


@pytest.fixture
def peer_model(respx_mock: respx.MockRouter) -> _PeerModel:
    respx_mock.get(url__regex=r".*").mock(return_value=httpx.Response(401))
    return _PeerModel(respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}"))


async def _stored_session(
    multiplex: _Multiplex, channel: str, cwd: Path | None = None
) -> str:
    """An idle session of alice's with one turn, closed: only its store holds it."""
    await multiplex.initialize(
        channel, account="alice", lends="alice-token", session_peers=True
    )
    started = await multiplex.request(
        channel,
        "session/start",
        {"agentConfig": {} if cwd is None else {"cwd": str(cwd)}},
    )
    session_id = started["state"]["session"]["id"]
    await multiplex.request(
        channel,
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "hello"}]},
    )
    await multiplex.wait_for_method(channel, "turn/completed")
    await _close(multiplex, channel)
    return session_id


async def _parked_sender(multiplex: _Multiplex, cwd: Path | None = None) -> str:
    """Alice's catalogue channel 1 lends; her chat on channel 2 starts the
    orchestrating turn, then closes, as on a restart that resumed the turn
    with no client: the turn carries on parked.
    """
    await multiplex.initialize(
        "1", account="alice", lends="alice-token", session_peers=True
    )
    await multiplex.initialize("2", account="alice", lends=None, session_peers=True)
    started = await multiplex.request(
        "2",
        "session/start",
        {
            "agentConfig": {
                "approvalPolicy": "auto-approve",
                **({} if cwd is None else {"cwd": str(cwd)}),
            }
        },
    )
    session_id = started["state"]["session"]["id"]
    await multiplex.request(
        "2",
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": _ORCHESTRATE}]},
    )
    await multiplex.wait_for_method("2", "turn/started")
    await _close(multiplex, "2")
    return session_id


async def _tool_results(client: _Multiplex, model: _PeerModel, count: int) -> list[Any]:
    results: list[Any] = []

    def received() -> bool:
        nonlocal results
        results = model.tool_results()
        if len(results) >= count:
            return True
        # Channel 2 may already have closed: its parked turn continues. A
        # completed turn, unlike a closed channel, cannot call the model again.
        assert "turn/completed" not in client.methods("2"), results
        return False

    await client.poll(received, f"{count} tool results")
    return results


async def _stored_state(
    multiplex: _Multiplex, channel: str, session_id: str
) -> dict[str, Any]:
    if channel not in multiplex.received:
        await multiplex.initialize(channel, account="alice", lends=None)
    read = await multiplex.request(channel, "session/read", {"sessionId": session_id})
    return read["state"]


def _history_texts(state: dict[str, Any]) -> list[str]:
    """What the session's next turn reads: a queued message waits in its context."""
    return [
        block["text"]
        for entry in state["history"]
        for block in entry.get("content", [])
        if block.get("type") == "text"
    ]


def _no_client_peer_requests(multiplex: _Multiplex) -> None:
    for channel in multiplex.received:
        assert not [
            method
            for method in multiplex.methods(channel)
            if method.startswith("session/peer/")
        ], channel


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_parked_turn_queues_a_message_in_a_closed_session(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path
) -> None:
    # Prepare
    target = await _stored_session(multiplex, "3")
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {"session_id": target, "message": "Go", "delivery": "queue"},
        }
    ]

    # Do: the parked turn sends to a session no channel holds.
    await _parked_sender(multiplex)
    [sent] = await _tool_results(multiplex, peer_model, 1)

    # Assert: delivered by the server, queued for the target's next turn, and
    # no turn started there.
    assert sent.get("session_id") == target, sent
    assert sent.get("queued") is True, sent
    _no_client_peer_requests(multiplex)
    await _released(_lease(tmp_path, target), multiplex)
    state = await _stored_state(multiplex, "4", target)
    assert "Go" in _history_texts(state)
    assert len(state["turns"]) == 1
    assert not peer_model.received("Go")


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_parked_turn_starts_a_turn_in_a_closed_session(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path
) -> None:
    # Prepare
    target = await _stored_session(multiplex, "3")
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {
                "session_id": target,
                "message": "Go",
                "delivery": "start_turn",
            },
        }
    ]

    # Do
    await _parked_sender(multiplex)
    [sent] = await _tool_results(multiplex, peer_model, 1)

    # Assert: the target ran a turn on the message, parked, then closed.
    assert sent.get("session_id") == target, sent
    assert sent.get("queued") is False, sent
    await multiplex.poll(lambda: peer_model.received("Go"), "turn on Go")
    await _released(_lease(tmp_path, target), multiplex)
    state = await _stored_state(multiplex, "4", target)
    assert [
        (entry["role"], entry["content"][0]["text"]) for entry in state["history"]
    ] == [
        ("user", "hello"),
        ("assistant", "Got it"),
        ("user", "Go"),
        ("assistant", "Got it"),
    ]
    assert state["turns"][-1]["status"] == "completed"
    _no_client_peer_requests(multiplex)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_closed_session_a_message_opens_leaves_out_withdrawn_folders(
    multiplex: _Multiplex,
    peer_model: _PeerModel,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """*Prepare*: An older Desktop opened a session with its shared
        attachments folder, which holds every session's attachments, beside
        the session's own folder inside it; the session is closed.
    *Do*: Desktop connects again, withdrawing the shared folder, and another
        session's parked turn starts a turn in the closed one.
    *Assert*: The server opens it for that turn with its own folder but not
        the shared one.
    """
    project = tmp_path_factory.mktemp("project").resolve()
    shared = tmp_path_factory.mktemp("code-attachments").resolve()
    own = shared / "session-a"
    own.mkdir()
    await multiplex.initialize("3", account="alice", lends="alice-token")
    started = await multiplex.request(
        "3",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "workspaceRoots": [str(project), str(shared), str(own)],
            }
        },
    )
    target = started["state"]["session"]["id"]
    await multiplex.request(
        "3",
        "turn/start",
        {"sessionId": target, "message": [{"type": "text", "text": "hello"}]},
    )
    await multiplex.wait_for_method("3", "turn/completed")
    await _close(multiplex, "3")
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {
                "session_id": target,
                "message": "Go",
                "delivery": "start_turn",
            },
        }
    ]
    withdrawn = {"withdrawnRoots": [str(shared)]}

    await multiplex.initialize(
        "1", account="alice", lends="alice-token", client_tools=withdrawn
    )
    await multiplex.initialize(
        "2", account="alice", lends=None, client_tools=withdrawn, session_peers=True
    )
    sender = await multiplex.request(
        "2", "session/start", {"agentConfig": {"approvalPolicy": "auto-approve"}}
    )
    await multiplex.request(
        "2",
        "turn/start",
        {
            "sessionId": sender["state"]["session"]["id"],
            "message": [{"type": "text", "text": _ORCHESTRATE}],
        },
    )
    await multiplex.wait_for_method("2", "turn/started")
    await _close(multiplex, "2")
    await multiplex.poll(lambda: peer_model.received("Go"), "turn on Go")

    roots = _extra_roots_told_on(peer_model, "Go")
    assert f" - {own}" in roots
    assert f" - {shared}" not in roots


def _extra_roots_told_on(model: _PeerModel, text: str) -> list[str]:
    """The extra folders the system prompt names in the model call on ``text``."""
    for call in model.route.calls:
        messages = json.loads(call.request.content)["messages"]
        if any(m["role"] == "user" and text in str(m["content"]) for m in messages):
            system = str(messages[0]["content"])
            return [line for line in system.splitlines() if line.startswith(" - ")]
    raise AssertionError(f"No model call on {text!r}")


def _git_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    repo = Repo.init(project, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (project / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    return project


def _earlier_worktree(tmp_path: Path, session_id: str) -> Path:
    """A managed worktree the stored session entered once and moved on from."""
    project = _git_project(tmp_path)
    with WorktreeRepository.open(
        project, trust_store=trusted_folders_manager.for_session()
    ) as worktrees:
        prepared = worktrees.prepare("earlier-checkout")
    if prepared.pending_hold is not None:
        prepared.pending_hold.release()
    managed = ManagedWorktree.at(prepared.path)
    assert managed is not None
    managed.claim.finish_starting()
    meta = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    data = json.loads(meta.read_text(encoding="utf-8"))
    data["worktrees"] = [
        {
            "id": str(uuid4()),
            "session_id": session_id,
            "path": str(prepared.path),
            "branch": prepared.branch,
            "repo_root": str(project),
            "discovered_at": "2026-12-09T15:50:47.048782+00:00",
        }
    ]
    meta.write_text(json.dumps(data), encoding="utf-8")
    return prepared.path


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
@pytest.mark.parametrize("delivery", ["queue", "start_turn"])
async def test_a_message_reaches_a_session_whose_earlier_worktree_is_being_removed(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path, delivery: str
) -> None:
    """*Prepare*: A stored session that once entered a second worktree, which a
        cleanup is removing right now.
    *Do*: Another session sends it a message.
    *Assert*: Delivered: a worktree the session has left never refuses a message.
    """
    # Prepare
    target = await _stored_session(multiplex, "3")
    await _released(_lease(tmp_path, target), multiplex)
    earlier = _earlier_worktree(tmp_path, target)
    claim = ManagedWorktree.at(earlier)
    assert claim is not None
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {"session_id": target, "message": "Go", "delivery": delivery},
        }
    ]

    # Do
    with claim.claim.removing() as acquired:
        assert acquired
        await _parked_sender(multiplex)
        [sent] = await _tool_results(multiplex, peer_model, 1)

    # Assert
    assert sent.get("session_id") == target, sent
    assert sent.get("queued") is (delivery == "queue"), sent
    assert "stored" not in sent, sent
    await _released(_lease(tmp_path, target), multiplex)
    assert "Go" in _history_texts(await _stored_state(multiplex, "4", target))


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
@pytest.mark.parametrize("delivery", ["queue", "start_turn"])
async def test_a_message_to_an_archived_or_unknown_session_names_the_reason(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path, delivery: str
) -> None:
    # Prepare
    target = await _stored_session(multiplex, "3")
    await _released(_lease(tmp_path, target), multiplex)
    await multiplex.initialize("4", account="alice", lends=None)
    await multiplex.request(
        "4", "session/archive", {"sessionId": target, "archived": True}
    )
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {"session_id": target, "message": "Go", "delivery": delivery},
        },
        *(
            {
                "name": "send_to_session",
                "arguments": {
                    "session_id": name,
                    "message": "Go",
                    "delivery": delivery,
                },
            }
            for name in (
                "00000000-0000-4000-8000-000000000000",
                "00000000",
                "lechat://code/00000000-0000-4000-8000-000000000000",
            )
        ),
    ]

    # Do
    await _parked_sender(multiplex)
    archived, *unknown = await _tool_results(multiplex, peer_model, 4)

    # Assert
    assert archived["result"]["error"]["details"] == {"reason": "session_archived"}
    assert [u["result"]["error"]["details"] for u in unknown] == [
        {"reason": "session_not_found"}
    ] * 3


async def _stored_session_in_a_worktree(
    multiplex: _Multiplex, tmp_path: Path
) -> tuple[Path, str, Path]:
    """A stored session that ran one turn in a worktree of a new project: the
    project, the session and the worktree.
    """
    project = _git_project(tmp_path)
    await multiplex.initialize(
        "3", account="alice", lends="alice-token", session_peers=True
    )
    started = await multiplex.request(
        "3",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "worktree": {"kind": "create", "name": "wt", "branch": "vibe/wt"},
            }
        },
    )
    target = started["state"]["session"]["id"]
    cwd = project

    async def in_its_worktree() -> bool:
        nonlocal cwd
        read = await multiplex.request("3", "session/read", {"sessionId": target})
        cwd = Path(read["state"]["session"]["cwd"])
        return cwd != project

    await multiplex.poll(in_its_worktree, "worktree checkout")
    await multiplex.request(
        "3",
        "turn/start",
        {"sessionId": target, "message": [{"type": "text", "text": "hello"}]},
    )
    await multiplex.wait_for_method("3", "turn/completed")
    await _close(multiplex, "3")
    await _released(_lease(tmp_path, target), multiplex)
    return project, target, cwd


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_message_reaches_a_session_whose_worktree_removal_starts_as_it_opens(
    multiplex: _Multiplex,
    peer_model: _PeerModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A stored session in its own worktree; a removal of it starts
        right after the open checked that none was running.
    *Do*: Another session sends it a message.
    *Assert*: Delivered: the open waits for the removal and goes on.
    """
    # Prepare
    project, target, cwd = await _stored_session_in_a_worktree(multiplex, tmp_path)
    managed = ManagedWorktree.at(cwd)
    assert managed is not None
    removals: list[Any] = []
    restore = SessionWorktrees.restore

    async def restore_then_start_removing(self: Any, *args: Any, **kwargs: Any) -> Any:
        restored = await restore(self, *args, **kwargs)
        if not removals:
            removal = managed.claim.removing()
            assert removal.__enter__()
            removals.append(removal)
            threading.Timer(0.5, lambda: removal.__exit__(None, None, None)).start()
        return restored

    monkeypatch.setattr(SessionWorktrees, "restore", restore_then_start_removing)
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {"session_id": target, "message": "Go", "delivery": "queue"},
        }
    ]

    # Do
    await _parked_sender(multiplex, project)
    [sent] = await _tool_results(multiplex, peer_model, 1)

    # Assert
    assert sent.get("session_id") == target, sent
    assert sent.get("queued") is True, sent
    assert "stored" not in sent, sent


def _unrestorable(project: Path, cwd: Path) -> str:
    """The worktree is gone and its snapshot is missing, so opening the
    session fails; returns the commit the snapshot is to point at, to repair.
    """
    managed = ManagedWorktree.at(cwd)
    assert managed is not None
    record = managed.claim.read()
    assert record is not None and record.base_commit is not None
    managed.claim.write_recovery(
        WorktreeRecoveryRecord(
            name=record.name,
            branch=record.branch,
            repo_root=record.repo_root,
            base_commit=record.base_commit,
            snapshot_ref="refs/vibe/reaped/missing",
            removed_at=datetime.now(UTC),
        )
    )
    managed.claim.delete()
    Repo(project).git.worktree("remove", "--force", str(cwd))
    return record.base_commit


def _stored_messages(tmp_path: Path, session_id: str) -> list[Any]:
    inbox = tmp_path / "sessions" / "unified" / session_id / "inbox.json"
    return json.loads(inbox.read_text(encoding="utf-8")) if inbox.exists() else []


def _store_inbox(meta: Path, messages: list[Any]) -> None:
    (meta.parent / "inbox.json").write_text(json.dumps(messages), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.usefixtures("short_credential_wait")
@pytest.mark.parametrize("delivery", ["queue", "start_turn"])
async def test_a_message_to_a_session_that_cannot_be_opened_is_queued_at_its_next_open(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path, delivery: str
) -> None:
    """*Prepare*: A stored session whose worktree is gone and cannot be
        restored, so opening it fails.
    *Do*: Another session sends it a message; then the snapshot is repaired
        and a client opens the session.
    *Assert*: The sender is told it is kept; the open queues it once, without
        starting a turn, and the inbox is empty.
    """
    # Prepare
    project, target, cwd = await _stored_session_in_a_worktree(multiplex, tmp_path)
    base = _unrestorable(project, cwd)
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {"session_id": target, "message": "Go", "delivery": delivery},
        }
    ]

    # Do
    await _parked_sender(multiplex, project)
    [sent] = await _tool_results(multiplex, peer_model, 1)

    # Assert
    assert sent.get("session_id") == target, sent
    assert sent.get("queued") is True, sent
    assert sent.get("stored") is True, sent
    [stored] = _stored_messages(tmp_path, target)
    assert stored["entries"][0]["content"][0]["text"] == "Go"
    Repo(project).git.update_ref("refs/vibe/reaped/missing", base)
    await multiplex.initialize("5", account="alice", lends="alice-token")
    await multiplex.request("5", "session/resume", {"sessionId": target})
    await multiplex.poll(lambda: not _stored_messages(tmp_path, target), "empty inbox")
    state = await _stored_state(multiplex, "5", target)
    assert [
        entry["content"][0]["text"]
        for entry in state["history"]
        if entry.get("role") == "user" and entry["content"][0]["text"] == "Go"
    ] == ["Go"]
    assert len(state["turns"]) == 1
    assert not peer_model.received("Go")


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_stored_message_this_build_cannot_read_stays_and_the_open_succeeds(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path
) -> None:
    # Prepare: a stored session with a message a newer build stored.
    target = await _stored_session(multiplex, "3")
    await _released(_lease(tmp_path, target), multiplex)
    meta = tmp_path / "sessions" / "unified" / target / "meta.json"
    messages = [{"idempotencyKey": "new", "unknown": True}]
    _store_inbox(meta, messages)

    # Do
    await multiplex.initialize("5", account="alice", lends="alice-token")
    await multiplex.request("5", "session/resume", {"sessionId": target})

    # Assert
    assert _stored_messages(tmp_path, target) == [
        {"idempotencyKey": "new", "unknown": True}
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_stored_message_stays_in_front_of_one_enqueued_with_the_open(
    multiplex: _Multiplex,
    peer_model: _PeerModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A stored message whose queueing is held until the test
        releases it.
    *Do*: A client opens the session, then, once the open has answered,
        enqueues its own message and releases the stored one.
    *Assert*: The open answers while the stored message is still held, and
        the client's message is queued after it.
    """
    # Prepare
    from vibe.app_server import _unified_harness_backend_adapter as adapter

    target = await _stored_session(multiplex, "3")
    await _released(_lease(tmp_path, target), multiplex)
    queued: list[str] = []
    live_entered = asyncio.Event()
    enqueue = adapter.UnifiedHarnessBackendAdapter.enqueue_turn

    async def held_enqueue(self: Any, params: Any) -> Any:
        text = params.user_entry.content[0].text
        if text == "old":
            await live_entered.wait()
        elif text == "live":
            live_entered.set()
        result = await enqueue(self, params)
        queued.append(text)
        return result

    monkeypatch.setattr(
        adapter.UnifiedHarnessBackendAdapter, "enqueue_turn", held_enqueue
    )
    meta = tmp_path / "sessions" / "unified" / target / "meta.json"
    messages = [
        {
            "sessionId": target,
            "idempotencyKey": "k-1",
            "entries": [
                {
                    "role": "user",
                    "entryId": "k-1",
                    "content": [{"type": "text", "text": "old"}],
                    "annotations": {},
                }
            ],
            "sender": {"sessionId": "someone"},
        }
    ]
    _store_inbox(meta, messages)

    # Do
    await multiplex.initialize("5", account="alice", lends="alice-token")
    # Only the live enqueue can release the stored one, after the open answers.
    await multiplex.request("5", "session/resume", {"sessionId": target})
    assert queued == []
    try:
        await multiplex.request(
            "5",
            "session/turn/enqueue",
            {
                "sessionId": target,
                "idempotencyKey": "live",
                "entries": [
                    {
                        "role": "user",
                        "entryId": "live",
                        "content": [{"type": "text", "text": "live"}],
                        "annotations": {},
                    }
                ],
            },
        )
    finally:
        live_entered.set()

    # Assert
    assert queued == ["old", "live"]


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.usefixtures("short_credential_wait")
@pytest.mark.parametrize(
    ("text", "starts_a_turn"),
    [
        ("plain words", False),
        ("/tmp/notes are here", False),
        ("/zzcloud the repo", True),
    ],
)
async def test_a_stored_message_invoking_a_skill_starts_its_turn_at_the_next_open(
    multiplex: _Multiplex,
    peer_model: _PeerModel,
    tmp_path: Path,
    config_dir: Path,
    text: str,
    starts_a_turn: bool,
) -> None:
    # Prepare: a skill the user may invoke, and a stored session with a
    # `start_turn` message left for it.
    skill = config_dir / "skills" / "zzcloud"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: zzcloud\ndescription: Audit the repository.\n---\nAudit it.\n",
        encoding="utf-8",
    )
    target = await _stored_session(multiplex, "3")
    await _released(_lease(tmp_path, target), multiplex)
    meta = tmp_path / "sessions" / "unified" / target / "meta.json"
    messages = [
        {
            "sessionId": target,
            "idempotencyKey": "k-1",
            "entries": [
                {
                    "role": "user",
                    "entryId": "k-1",
                    "content": [{"type": "text", "text": text}],
                    "annotations": {},
                }
            ],
            "sender": {"sessionId": "someone"},
        }
    ]
    _store_inbox(meta, messages)

    # Do
    await multiplex.initialize("5", account="alice", lends="alice-token")
    await multiplex.request("5", "session/resume", {"sessionId": target})

    # Assert: a message naming a skill can only start a turn, so it does; any
    # other waits in the session without one.
    await multiplex.poll(lambda: not _stored_messages(tmp_path, target), "empty inbox")
    if starts_a_turn:
        await multiplex.poll(
            lambda: peer_model.received(text), "turn on the stored message"
        )
    else:
        await asyncio.sleep(1)
        assert not peer_model.received(text)


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.usefixtures("short_credential_wait")
@pytest.mark.parametrize("restore_s", [0.5, 3.0])
async def test_a_stored_message_naming_a_skill_waits_for_the_skills_the_open_restores(
    restore_s: float,
    multiplex: _Multiplex,
    peer_model: _PeerModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Three stored messages, the second naming a skill, and an open
        that restores its skills only after its response, as for cloud skills.
    *Do*: A client opens the session.
    *Assert*: The first is queued within the open; the others, in order, once
        the restore is over, however long it takes, when `enqueue_turn` can
        tell whether one invokes a skill.
    """
    # Prepare
    from vibe.app_server import _unified_harness_backend_adapter as adapter
    from vibe.core.utils.fetch_wait import FetchWait

    target = await _stored_session(multiplex, "3")
    await _released(_lease(tmp_path, target), multiplex)
    seen: list[str] = []

    def start_registry_sync(self: Any) -> None:
        async def restore() -> None:
            await asyncio.sleep(restore_s)
            seen.append("restored")

        self._skill_restore_wait = FetchWait(
            asyncio.ensure_future(restore()), name="skills", cap_seconds=1
        )

    enqueue = adapter.UnifiedHarnessBackendAdapter.enqueue_turn

    async def recording_enqueue(self: Any, params: Any) -> Any:
        seen.append(params.user_entry.content[0].text)
        return await enqueue(self, params)

    monkeypatch.setattr(
        adapter.UnifiedHarnessBackendAdapter, "start_registry_sync", start_registry_sync
    )
    monkeypatch.setattr(
        adapter.UnifiedHarnessBackendAdapter, "enqueue_turn", recording_enqueue
    )
    meta = tmp_path / "sessions" / "unified" / target / "meta.json"
    messages = [
        {
            "sessionId": target,
            "idempotencyKey": key,
            "entries": [
                {
                    "role": "user",
                    "entryId": key,
                    "content": [{"type": "text", "text": text}],
                    "annotations": {},
                }
            ],
            "sender": {"sessionId": "someone"},
        }
        for key, text in (("k-1", "one"), ("k-2", "/zzcloud the repo"), ("k-3", "two"))
    ]
    _store_inbox(meta, messages)

    # Do
    await multiplex.initialize("5", account="alice", lends="alice-token")
    await multiplex.request("5", "session/resume", {"sessionId": target})

    # Assert
    await multiplex.poll(lambda: not _stored_messages(tmp_path, target), "empty inbox")
    assert seen == ["one", "restored", "/zzcloud the repo", "two"]


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_message_to_an_archived_session_that_cannot_be_opened_is_refused(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path
) -> None:
    # Prepare: archived, and its worktree gone, as a cleanup leaves it.
    project, target, cwd = await _stored_session_in_a_worktree(multiplex, tmp_path)
    _unrestorable(project, cwd)
    await multiplex.initialize("4", account="alice", lends=None)
    await multiplex.request(
        "4", "session/archive", {"sessionId": target, "archived": True}
    )
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {"session_id": target, "message": "Go", "delivery": "queue"},
        }
    ]

    # Do
    await _parked_sender(multiplex, project)
    [sent] = await _tool_results(multiplex, peer_model, 1)

    # Assert
    assert sent["result"]["error"]["details"] == {"reason": "session_archived"}, sent
    assert _stored_messages(tmp_path, target) == []


@pytest.mark.asyncio
@pytest.mark.timeout(90)
async def test_a_send_to_a_target_slow_to_open_answers_while_it_still_opens(
    multiplex: _Multiplex,
    peer_model: _PeerModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: the target is released as an idle one in Desktop is, then opens
    # only once the test lets it, as a large session takes a while to; the send
    # waits 2 s of it.
    from vibe.app_server import _idle_release, _session_peers
    from vibe.app_server.server import AppServer

    target = await _stored_session(multiplex, "3")
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 0.3)
    await multiplex.initialize(
        "5",
        account="alice",
        lends="alice-token",
        client_tools={"idleSessionRelease": True},
    )
    await multiplex.request("5", "session/resume", {"sessionId": target})
    await multiplex.wait_for_method("5", "session/released")
    await _close(multiplex, "5")
    await _released(_lease(tmp_path, target), multiplex)
    own_channel_request = AppServer._own_channel_request
    opening: list[asyncio.Task[Any]] = []
    open_target = asyncio.Event()

    def slow_own_channel_request(self: Any) -> Any:
        request = own_channel_request(self)
        if request is None:
            return request

        async def slow(session_id: str, method: str, params: dict[str, Any]) -> Any:
            if session_id == target:
                delivery = asyncio.current_task()
                assert delivery is not None
                opening.append(delivery)
                await open_target.wait()
            return await request(session_id, method, params)

        return slow

    monkeypatch.setattr(AppServer, "_own_channel_request", slow_own_channel_request)
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 2)
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {"session_id": target, "message": "Go", "delivery": "queue"},
        }
    ]

    # Do: a chat open in Desktop sends to it.
    await multiplex.initialize(
        "2", account="alice", lends="alice-token", session_peers=True
    )
    started = await multiplex.request(
        "2", "session/start", {"agentConfig": {"approvalPolicy": "auto-approve"}}
    )
    await multiplex.request(
        "2",
        "turn/start",
        {
            "sessionId": started["state"]["session"]["id"],
            "message": [{"type": "text", "text": _ORCHESTRATE}],
        },
    )
    # Assert: taken while the target still opens, then delivered, not dropped.
    try:
        [sent] = await _tool_results(multiplex, peer_model, 1)
        assert sent.get("queued") is True, sent
        assert sent.get("target_opening") is True, sent
        [delivery] = opening
        assert not delivery.done(), sent
    finally:
        open_target.set()
    # Before the request acquires its lease the lock can look free too.
    await delivery
    await _released(_lease(tmp_path, target), multiplex)
    assert "Go" in _history_texts(await _stored_state(multiplex, "4", target))


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_parked_turn_reaches_a_session_another_channel_holds(
    multiplex: _Multiplex, peer_model: _PeerModel
) -> None:
    # Prepare: Desktop shows the target, idle, on channel 5.
    target = await _stored_session(multiplex, "3")
    await multiplex.initialize(
        "5", account="alice", lends="alice-token", session_peers=True
    )
    await multiplex.request("5", "session/resume", {"sessionId": target})
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {
                "session_id": target,
                "message": "Queued",
                "delivery": "queue",
            },
        },
        {
            "name": "send_to_session",
            "arguments": {
                "session_id": target,
                "message": "Go",
                "delivery": "start_turn",
            },
        },
    ]

    # Do
    await _parked_sender(multiplex)
    queued, started = await _tool_results(multiplex, peer_model, 2)

    # Assert: the queued one waits; the other starts a turn the viewing
    # channel sees, as when Desktop enqueued it.
    assert queued.get("queued") is True, queued
    assert started.get("queued") is False, started
    await multiplex.wait_for_method("5", "turn/started")
    await multiplex.poll(lambda: peer_model.received("Go"), "turn on Go")
    _no_client_peer_requests(multiplex)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_parked_turn_lists_reads_and_archives_other_sessions(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path
) -> None:
    # Prepare: Desktop's sidebar, on a channel of its own, follows stored
    # sessions.
    target = await _stored_session(multiplex, "3")
    peer_model.calls = [
        {"name": "list_sessions", "arguments": {}},
        {"name": "read_session", "arguments": {"session_id": target}},
        {"name": "archive_sessions", "arguments": {"session_ids": [target]}},
    ]
    await multiplex.initialize("5", account="alice", lends=None)
    await multiplex.request("5", "session/stored/subscribe", {})

    # Do
    sender = await _parked_sender(multiplex)
    listed, read, archived = await _tool_results(multiplex, peer_model, 3)

    # Assert
    assert [s["session_id"] for s in listed.get("sessions", [])] == [target], listed
    assert listed["sessions"][0]["status"] == "idle", listed
    assert sender not in json.dumps(listed)
    assert read["status"] == "idle", read
    assert [(m["role"], m["text"]) for m in read["messages"]] == [
        ("user", "hello"),
        ("assistant", "Got it"),
    ], read
    assert [s["session_id"] for s in archived["archived"]] == [target], archived
    state = await _stored_state(multiplex, "4", target)
    assert state["session"]["archivedAt"] is not None
    assert {
        "method": "session/stored/updated",
        "params": {"sessionId": target, "earlierSessionIds": []},
    }.items() <= _last_notification(multiplex, "5", "session/stored/updated").items()
    _no_client_peer_requests(multiplex)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_parked_session_stops_when_its_turn_end_never_comes(
    multiplex: _Multiplex,
    peer_model: _PeerModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: the turn asks to archive its session, but the end of the turn
    # never reaches the observer that would start the archive.
    from vibe.app_server import _unified_harness_backend_adapter

    monkeypatch.setattr(
        _unified_harness_backend_adapter, "_TURN_END_ACTIONS_GRACE_S", 1
    )
    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_act_when_turn_ends", lambda self, event: None
    )
    peer_model.calls = [{"name": "archive_sessions", "arguments": {}}]

    # Do
    sender = await _parked_sender(multiplex)
    await _tool_results(multiplex, peer_model, 1)

    # Assert: it does not stay open for an archive that will not come.
    await _released(_lease(tmp_path, sender), multiplex)


async def _cleared_session(multiplex: _Multiplex, channel: str) -> tuple[str, str]:
    """A session of alice's with a turn before and after a ``/clear``, closed:
    the ids before and after.
    """
    await multiplex.initialize(
        channel, account="alice", lends="alice-token", session_peers=True
    )
    started = await multiplex.request(channel, "session/start", {"agentConfig": {}})
    before = started["state"]["session"]["id"]
    await multiplex.request(
        channel,
        "turn/start",
        {"sessionId": before, "message": [{"type": "text", "text": "before clear"}]},
    )
    await multiplex.wait_for_method(channel, "turn/completed")
    cleared = await multiplex.request(
        channel, "session/history/clear", {"sessionId": before}
    )
    after = cleared["state"]["session"]["id"]
    await multiplex.request(
        channel,
        "turn/start",
        {"sessionId": after, "message": [{"type": "text", "text": "after clear"}]},
    )
    await multiplex.wait_for(
        channel,
        "turn/completed after the clear",
        lambda frame: (
            frame is not None
            and frame.get("method") == "turn/completed"
            and frame["params"].get("sessionId") == after
        ),
    )
    await _close(multiplex, channel)
    return before, after


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_an_id_from_before_a_clear_names_the_conversation_it_started(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path
) -> None:
    # Prepare: a session cleared once, closed, so no process holds it.
    before, after = await _cleared_session(multiplex, "3")
    peer_model.calls = [
        {"name": "list_sessions", "arguments": {}},
        {"name": "read_session", "arguments": {"session_id": before}},
        {
            "name": "send_to_session",
            "arguments": {
                "session_id": before,
                "message": "For the cleared one",
                "delivery": "queue",
            },
        },
    ]

    # Do
    await _parked_sender(multiplex)
    listed, read, sent = await _tool_results(multiplex, peer_model, 3)

    # Assert: only the conversation the clear started is a peer, and the
    # earlier id reaches it.
    assert [s["session_id"] for s in listed.get("sessions", [])] == [after], listed
    assert "after clear" in json.dumps(read), read
    assert "before clear" not in json.dumps(read), read
    # Answered with the conversation reached, so a link to it opens that one.
    assert sent["session_id"] == after, sent
    assert read["session_id"] == after, read
    assert "For the cleared one" in _history_texts(
        await _stored_state(multiplex, "4", after)
    )
    assert "For the cleared one" not in _history_texts(
        await _stored_state(multiplex, "4", before)
    )


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_change_to_a_cleared_session_is_announced_with_its_earlier_ids(
    multiplex: _Multiplex, peer_model: _PeerModel
) -> None:
    # Prepare: a session cleared once, closed; Desktop's sidebar may still
    # name it by its id from before the clear.
    before, after = await _cleared_session(multiplex, "3")
    peer_model.calls = [
        {"name": "archive_sessions", "arguments": {"session_ids": [before]}}
    ]
    await multiplex.initialize("5", account="alice", lends=None)
    await multiplex.request("5", "session/stored/subscribe", {})

    # Do
    await _parked_sender(multiplex)
    (archived,) = await _tool_results(multiplex, peer_model, 1)

    # Assert
    assert [s["session_id"] for s in archived["archived"]] == [after], archived
    assert _last_notification(multiplex, "5", "session/stored/updated")["params"] == {
        "sessionId": after,
        "earlierSessionIds": [before],
    }


@pytest.fixture
def west_of_utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait", "west_of_utc")
async def test_a_cleared_session_taken_up_again_is_its_own_again(
    multiplex: _Multiplex, peer_model: _PeerModel
) -> None:
    # Prepare: the conversation from before the clear takes a turn again.
    before, after = await _cleared_session(multiplex, "3")
    await multiplex.initialize("5", account="alice", lends="alice-token")
    await multiplex.request("5", "session/resume", {"sessionId": before})
    await multiplex.request(
        "5",
        "turn/start",
        {"sessionId": before, "message": [{"type": "text", "text": "back again"}]},
    )
    await multiplex.wait_for_method("5", "turn/completed")
    await _close(multiplex, "5")
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {
                "session_id": before,
                "message": "For the one taken up again",
                "delivery": "queue",
            },
        }
    ]

    # Do
    await _parked_sender(multiplex)
    [sent] = await _tool_results(multiplex, peer_model, 1)

    # Assert: its id names it, not the conversation its clear started.
    assert sent["session_id"] == before, sent
    assert "For the one taken up again" in _history_texts(
        await _stored_state(multiplex, "4", before)
    )
    assert "For the one taken up again" not in _history_texts(
        await _stored_state(multiplex, "4", after)
    )


def _last_notification(
    multiplex: _Multiplex, channel: str, method: str
) -> dict[str, Any]:
    sent = [
        message
        for message in multiplex.received.get(channel, [])
        if message is not None and message.get("method") == method
    ]
    assert sent, f"No {method} on channel {channel}"
    return sent[-1]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_parked_turn_reaches_a_session_another_process_holds(
    multiplex: _Multiplex,
    peer_model: _PeerModel,
    monkeypatch: pytest.MonkeyPatch,
    config_dir: Path,
) -> None:
    from vibe.app_server import _session_peer_routing
    from vibe.app_server._turns_in_flight_peers import APP_SERVERS, TurnsInFlightPeers
    from vibe.app_server.protocol import TurnsInFlightReadResponse

    # Prepare: another app-server process, 4242, holds the target open.
    target = await _stored_session(multiplex, "3")
    asked: list[tuple[str, str, dict[str, Any]]] = []

    async def nothing(*_args: Any) -> TurnsInFlightReadResponse:
        return TurnsInFlightReadResponse(status="listed")

    async def held_there(
        session_id: str, method: str, params: dict[str, Any], *, owner: Any = None
    ) -> dict[str, Any] | None:
        asked.append((session_id, method, params))
        if method == "session/turn/enqueue":
            return {"queueItemId": "q-1", "waits": True}
        return None

    other = TurnsInFlightPeers(
        nothing, config_dir / APP_SERVERS, held_there, process_id=4242
    )
    await other.start()
    sweep = _session_peer_routing.sweep_session_leases
    monkeypatch.setattr(
        _session_peer_routing,
        "sweep_session_leases",
        lambda root: sweep(root) | {target: 4242},
    )
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {"session_id": target, "message": "Go", "delivery": "queue"},
        }
    ]

    # Do
    try:
        await _parked_sender(multiplex)
        [sent] = await _tool_results(multiplex, peer_model, 1)
    finally:
        await other.close()

    # Assert: the holding process took the message, as its sender sent it.
    assert sent.get("queued") is True, sent
    [enqueue] = [
        params for _, method, params in asked if method == "session/turn/enqueue"
    ]
    assert enqueue["sessionId"] == target
    assert enqueue["delivery"] == "queue"
    assert enqueue["entries"][0]["content"][0]["text"] == "Go"
    assert "sender" in enqueue


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
async def test_a_session_another_app_holds_and_that_cannot_be_asked_is_busy(
    multiplex: _Multiplex, peer_model: _PeerModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _session_peer_routing

    # Prepare: a process that is no multiplexed peer, 4343, holds the target.
    target = await _stored_session(multiplex, "3")
    sweep = _session_peer_routing.sweep_session_leases
    monkeypatch.setattr(
        _session_peer_routing,
        "sweep_session_leases",
        lambda root: sweep(root) | {target: 4343},
    )
    peer_model.calls = [
        {"name": "list_sessions", "arguments": {}},
        {
            "name": "send_to_session",
            "arguments": {"session_id": target, "message": "Go", "delivery": "queue"},
        },
    ]

    # Do
    await _parked_sender(multiplex)
    listed, refused = await _tool_results(multiplex, peer_model, 2)

    # Assert: listed as working elsewhere; the send names the holder.
    [summary] = listed["sessions"]
    assert (summary["status"], summary["status_detail"]) == (
        "working",
        "Open in another process",
    )
    error = refused["result"]["error"]
    assert error["details"] == {"reason": "session_busy", "process_id": 4343}, error


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_sender_with_no_account_starts_a_turn_in_a_closed_session(
    multiplex: _Multiplex, peer_model: _PeerModel, tmp_path: Path
) -> None:
    # Prepare: no channel names an account.
    await multiplex.initialize("3", session_peers=True)
    started = await multiplex.request("3", "session/start", {"agentConfig": {}})
    target = started["state"]["session"]["id"]
    await multiplex.request(
        "3",
        "turn/start",
        {"sessionId": target, "message": [{"type": "text", "text": "hello"}]},
    )
    await multiplex.wait_for_method("3", "turn/completed")
    await _close(multiplex, "3")
    # Closed, not parked: a parked session borrows no sign-in without an account.
    await _released(_lease(tmp_path, target), multiplex)
    peer_model.calls = [
        {
            "name": "send_to_session",
            "arguments": {
                "session_id": target,
                "message": "Go",
                "delivery": "start_turn",
            },
        }
    ]

    # Do
    await multiplex.initialize("2", session_peers=True)
    sender = await multiplex.request(
        "2", "session/start", {"agentConfig": {"approvalPolicy": "auto-approve"}}
    )
    await multiplex.request(
        "2",
        "turn/start",
        {
            "sessionId": sender["state"]["session"]["id"],
            "message": [{"type": "text", "text": _ORCHESTRATE}],
        },
    )
    [sent] = await _tool_results(multiplex, peer_model, 1)

    # Assert: the target opened, ran the turn on its own, then closed.
    assert sent.get("queued") is False, sent
    await multiplex.poll(lambda: peer_model.received("Go"), "turn on Go")
    await _released(_lease(tmp_path, target), multiplex)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("short_credential_wait")
@pytest.mark.parametrize("late", [None, "settle", "observer"])
async def test_a_parked_turn_archives_its_own_session_once_it_ends(
    multiplex: _Multiplex,
    peer_model: _PeerModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    late: str | None,
) -> None:
    # Prepare: on a loaded machine, the turn's end can take a while to settle,
    # or to reach the observer that starts the archive, so the park watcher
    # sees the turn over first.
    peer_model.calls = [{"name": "archive_sessions", "arguments": {}}]
    if late == "observer":
        observe = UnifiedHarnessBackendAdapter._act_when_turn_ends

        def later(
            self: UnifiedHarnessBackendAdapter, event: Mapping[str, object]
        ) -> None:
            asyncio.get_running_loop().call_later(2, observe, self, event)

        monkeypatch.setattr(UnifiedHarnessBackendAdapter, "_act_when_turn_ends", later)
    if late == "settle":
        settle = UnifiedHarnessBackendAdapter._await_turn_settled

        async def slowly(self: UnifiedHarnessBackendAdapter) -> None:
            await asyncio.sleep(2)
            await settle(self)

        monkeypatch.setattr(UnifiedHarnessBackendAdapter, "_await_turn_settled", slowly)

    # Do: the parked turn asks to archive its own session, then ends.
    sender = await _parked_sender(multiplex)
    await _tool_results(multiplex, peer_model, 1)
    await _released(_lease(tmp_path, sender), multiplex)

    # Assert: the server archived it, with no client to ask.
    state = await _stored_state(multiplex, "4", sender)
    assert state["session"]["archivedAt"] is not None
    _no_client_peer_requests(multiplex)
