"""Tests for shared TargetRuntimeHost, close_session, lazy local Host, and target context skipping."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import threading
from typing import Any

from mistralai.vibe.harness.app_server.session.local_store import FileSessionLock
import pytest
import pytest_asyncio

from mistralai_vibe_local_harness.vibe._storage import SessionLease
from tests.app_server._context_builder_stub import as_runtime_context_builder
from vibe.app_server import _runtime, _target_session_store
from vibe.app_server._connection_protocol import ClientCapabilities, ClientInfo
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._runtime_host_port import TARGET_JOURNAL
from vibe.app_server._target_runtime import TargetRuntimeHost
from vibe.app_server.client import AppServerClient, AppServerResponseError
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ConfigReloadParams,
    ConfigWriteResponse,
    ModelConfigWriteParams,
    ProtocolErrorCode,
    RuntimeMutationStatus,
    SessionContinueParams,
    SessionDeleteParams,
    SessionHistoryClearParams,
    SessionHistoryClearResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    SessionRewindParams,
    SessionRewindResponse,
    SessionRewindSummarizeParams,
    SessionRewindSummarizeResponse,
    SessionStartParams,
    SessionStartResponse,
    SessionStopParams,
    TurnStartParams,
)
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.session.session_lease import held_session_ids


@dataclass
class _RecordedRequest:
    path: str
    headers: dict[str, str]
    body: dict[str, Any]
    conn_id: int = 0
    header_values: dict[str, list[str]] = field(default_factory=dict)


_OPENAI_RESPONSES_OK_SSE = (
    b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
    b'data: {"type":"response.completed","response":{"output":[],"usage":{"input_tokens":1,"output_tokens":1}}}\n\n'
)

_ANTHROPIC_OK_SSE = (
    b'data: {"type":"message_start","message":{"usage":{"input_tokens":1,"output_tokens":1}}}\n\n'
    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n'
    b'data: {"type":"content_block_stop","index":0}\n\n'
    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
)


@dataclass
class _FakeOpenAIServer:
    """Minimal localhost OpenAI-compatible SSE server usable by both local (httpx2) and target (httpx)."""

    responder: Callable[[_RecordedRequest], tuple[str, int, int]] | None = None
    keep_alive: bool = False
    requests: list[_RecordedRequest] = field(default_factory=list)
    _server: asyncio.Server | None = None
    _writers: set[asyncio.StreamWriter] = field(default_factory=set)
    _next_conn_id: int = 0
    port: int = 0

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        self.port = sock.getsockname()[1]
        return self.port

    async def close(self) -> None:
        for writer in list(self._writers):
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _send(
        self, writer: asyncio.StreamWriter, content_type: bytes, payload: bytes
    ) -> None:
        conn = b"keep-alive" if self.keep_alive else b"close"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: "
            + content_type
            + f"\r\nContent-Length: {len(payload)}\r\nConnection: ".encode("ascii")
            + conn
            + b"\r\n\r\n"
            + payload
        )
        await writer.drain()

    async def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._next_conn_id += 1
        conn_id = self._next_conn_id
        self._writers.add(writer)
        try:
            while await self._handle(reader, writer, conn_id) and self.keep_alive:
                pass
        finally:
            self._writers.discard(writer)
            writer.close()

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        conn_id: int = 0,
    ) -> bool:
        try:
            request_line = await reader.readline()
            if not request_line:
                return False
            parts = request_line.decode("latin-1").strip().split(" ")
            path = parts[1] if len(parts) > 1 else "/"
            headers: dict[str, str] = {}
            header_values: dict[str, list[str]] = {}
            while True:
                line = await reader.readline()
                if not line or line in {b"\r\n", b"\n"}:
                    break
                name, _, value = line.decode("latin-1").partition(":")
                key = name.strip().lower()
                val = value.strip()
                headers[key] = val
                header_values.setdefault(key, []).append(val)
            length = int(headers.get("content-length", "0"))
            raw_body = await reader.readexactly(length) if length > 0 else b""
            if path.endswith("/models"):
                payload = json.dumps({
                    "object": "list",
                    "data": [{"id": "fake-model", "max_context_length": 128000}],
                }).encode("utf-8")
                await self._send(writer, b"application/json", payload)
                return True
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            recorded = _RecordedRequest(
                path=path,
                headers=headers,
                body=body,
                conn_id=conn_id,
                header_values=header_values,
            )
            self.requests.append(recorded)
            if path.startswith("/v1/models/"):
                model_id = path.rsplit("/", 1)[-1]
                cat = (
                    {"id": model_id, "max_input_tokens": 200000, "max_tokens": 8192}
                    if model_id.startswith("claude-")
                    else {"id": model_id, "max_context_length": 128000}
                )
                await self._send(
                    writer, b"application/json", json.dumps(cat).encode("utf-8")
                )
                return True
            if path.endswith("/messages"):
                await self._send(writer, b"text/event-stream", _ANTHROPIC_OK_SSE)
                return True
            if path.endswith("/responses"):
                await self._send(writer, b"text/event-stream", _OPENAI_RESPONSES_OK_SSE)
                return True
            if self.responder is not None:
                text, prompt_tokens, completion_tokens = self.responder(recorded)
            else:
                text, prompt_tokens, completion_tokens = ("ok", 20, 10)
            chunks = [
                {
                    "id": "cmpl-test",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": "fake-model",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": text},
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": "cmpl-test",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": "fake-model",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": prompt_tokens + completion_tokens,
                    },
                },
            ]
            sse = (
                "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
                + "data: [DONE]\n\n"
            ).encode("utf-8")
            await self._send(writer, b"text/event-stream", sse)
            return True
        except (asyncio.IncompleteReadError, ConnectionError):
            return False


def _write_config(
    config_dir: Path,
    sessions_dir: Path,
    *,
    port: int,
    target_runtime: bool = True,
    active_model: str = "test-model",
    providers_toml: str | None = None,
) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    target_flag = "true" if target_runtime else "false"
    header = (
        f'active_model = "{active_model}"\n'
        f"experimental_target_runtime = {target_flag}\n"
        "enable_telemetry = false\n"
        "enable_otel = false\n"
        "\n"
        "[session_logging]\n"
        "enabled = true\n"
        f'save_dir = "{sessions_dir.as_posix()}"\n'
        "generate_titles = false\n"
        "\n"
    )
    body = providers_toml or (
        "[[providers]]\n"
        'name = "mistral"\n'
        f'api_base = "http://127.0.0.1:{port}/v1"\n'
        'api_key_env_var = "MISTRAL_API_KEY"\n'
        'backend = "mistral"\n'
        "\n"
        "[[models]]\n"
        'name = "fake-model"\n'
        'provider = "mistral"\n'
        'alias = "test-model"\n'
        "max_context_length = 128000\n"
        "input_price = 1.0\n"
        "output_price = 2.0\n"
    )
    (config_dir / "config.toml").write_text(header + body, encoding="utf-8")


@asynccontextmanager
async def _open_channel(
    process_services: ProcessServices, *, credentials: dict[str, str] | None = None
) -> AsyncIterator[tuple[AppServerClient, HarnessProcess]]:
    client_transport, server_transport = memory_transport_pair()
    process = HarnessProcess(
        HarnessFilesManager(sources=("user",)),
        services=process_services,
        credentials=credentials,
    )
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.initialize(
            ClientInfo(name="test-client", version="1"),
            ClientCapabilities(callback_kinds=["approval"]),
        )
        await client.notify("initialized")
        yield client, process
    finally:
        await client.close()
        await harness._server.close()
        await process.close()


async def _until_idle(client: AppServerClient, session_id: str) -> None:
    async with asyncio.timeout(10):
        while True:
            read = SessionReadResponse.model_validate(
                await client.request(
                    "session/read", SessionReadParams(session_id=session_id)
                )
            )
            turns = read.state.turns or []
            if turns and turns[-1].status.value != "in_progress":
                return
            await asyncio.sleep(0.02)


async def _run_turn(client: AppServerClient, session_id: str, text: str) -> None:
    await client.request(
        "turn/start",
        TurnStartParams(session_id=session_id, message=[TextContentBlock(text=text)]),
    )
    await _until_idle(client, session_id)


@pytest_asyncio.fixture
async def target_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Path, Path, Path, _FakeOpenAIServer]]:
    vibe_home = tmp_path / "vibe_home"
    sessions_dir = tmp_path / "sessions"
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    server = _FakeOpenAIServer()
    port = await server.start()
    _write_config(vibe_home, sessions_dir, port=port, target_runtime=True)
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.setenv("MISTRAL_API_KEY", "default-key")
    monkeypatch.setenv("VIBE_TEST_DISABLE_AUTO_TITLE", "1")
    try:
        yield vibe_home, sessions_dir, workdir, server
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_multiplexed_target_channels_share_one_target_runtime_host_and_store(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Two channels in one process share one TargetRuntimeHost, TargetSessionStore, and LocalSessionManager."""
    _, sessions_dir, workdir, _ = target_env

    async with (
        _open_channel(process_services) as (client_a, _proc_a),
        _open_channel(process_services) as (client_b, _proc_b),
    ):
        start_a = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        start_b = SessionStartResponse.model_validate(
            await client_b.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        await _run_turn(client_a, start_a.state.session.id, "hello from A")
        await _run_turn(client_b, start_b.state.session.id, "hello from B")

        host_a = process_services.target_runtimes.for_storage_root(str(sessions_dir))
        host_b = process_services.target_runtimes.for_storage_root(
            str(sessions_dir) + "/"
        )
        assert isinstance(host_a, TargetRuntimeHost)
        assert host_a is host_b
        assert len(process_services.target_runtimes._hosts) == 1
        store = host_a._store
        assert store is not None
        listed = set(store._manager.listed_session_ids())
        assert {start_a.state.session.id, start_b.state.session.id} <= listed


@pytest.mark.asyncio
async def test_closing_one_channel_keeps_shared_target_runtime_alive_for_other_channels(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Closing Channel A releases Session A while Channel B keeps running on the shared manager."""
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_b, _proc_b):
        start_b = SessionStartResponse.model_validate(
            await client_b.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid_b = start_b.state.session.id
        await _run_turn(client_b, sid_b, "turn 1 on B")

        async with _open_channel(process_services) as (client_a, _proc_a):
            start_a = SessionStartResponse.model_validate(
                await client_a.request(
                    "session/start",
                    SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
                )
            )
            sid_a = start_a.state.session.id
            await _run_turn(client_a, sid_a, "turn 1 on A")
            await client_a.request("session/stop", SessionStopParams(session_id=sid_a))

        host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
        assert host._http_pool is process_services.http_pool
        store = host._store
        assert store is not None
        assert sid_a not in store._open
        assert sid_a not in store._bound
        assert sid_a not in store._runtime
        assert sid_a not in store._manager.listed_session_ids()
        assert sid_b in store._manager.listed_session_ids()

        await _run_turn(client_b, sid_b, "turn 2 on B")


@pytest.mark.asyncio
async def test_shared_target_store_isolates_credentials_workspaces_and_budgets_across_accounts(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    """Two channels with different credentials, workspaces, and budgets stay strictly isolated."""
    _, _, _, server = target_env
    dir_a = tmp_path / "ws_a"
    dir_b = tmp_path / "ws_b"
    dir_a.mkdir()
    dir_b.mkdir()

    seen_auth_by_prompt: dict[str, str | None] = {}

    def respond(req: _RecordedRequest) -> tuple[str, int, int]:
        prompt_text = json.dumps(req.body.get("messages", []))
        auth = req.headers.get("authorization")
        if "TOKEN_CHECK_A" in prompt_text:
            seen_auth_by_prompt["A"] = auth
            return ("reply A", 150, 100)
        if "TOKEN_CHECK_B" in prompt_text:
            seen_auth_by_prompt["B"] = auth
            return ("reply B", 10, 10)
        return ("fallback", 10, 10)

    server.responder = respond

    async with (
        _open_channel(
            process_services, credentials={"MISTRAL_API_KEY": "secret-account-A"}
        ) as (client_a, _),
        _open_channel(
            process_services, credentials={"MISTRAL_API_KEY": "secret-account-B"}
        ) as (client_b, _),
    ):
        start_a = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(dir_a), max_session_tokens=200)
                ),
            )
        )
        start_b = SessionStartResponse.model_validate(
            await client_b.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(dir_b), max_session_tokens=5000)
                ),
            )
        )
        sid_a = start_a.state.session.id
        sid_b = start_b.state.session.id

        await _run_turn(client_a, sid_a, "TOKEN_CHECK_A")
        await _run_turn(client_b, sid_b, "TOKEN_CHECK_B")

        assert seen_auth_by_prompt["A"] == "Bearer secret-account-A"
        assert seen_auth_by_prompt["B"] == "Bearer secret-account-B"

        # Session A spent 250 tokens (> 200 budget), so its next turn stops on budget,
        # while Session B's 5000-token budget still runs cleanly!
        await _run_turn(client_a, sid_a, "OVER_BUDGET_A")
        read_a = SessionReadResponse.model_validate(
            await client_a.request("session/read", SessionReadParams(session_id=sid_a))
        )
        assert read_a.state.turns is not None
        assert read_a.state.turns[-1].status.value == "interrupted"

        await _run_turn(client_b, sid_b, "TOKEN_CHECK_B")
        read_b = SessionReadResponse.model_validate(
            await client_b.request("session/read", SessionReadParams(session_id=sid_b))
        )
        assert read_b.state.turns is not None
        assert read_b.state.turns[-1].status.value == "completed"

        # Verify workspace isolation on the shared TargetSessionStore.
        host = process_services.target_runtimes.for_storage_root(str(target_env[1]))
        assert host._store is not None
        assert host._store._open[sid_a].workspace == dir_a.resolve()
        assert host._store._open[sid_b].workspace == dir_b.resolve()

        # Channel B cannot resume Session A while Channel A holds it open.
        with pytest.raises(AppServerResponseError) as exc_info:
            await client_b.request(
                "session/resume", SessionResumeParams(session_id=sid_a)
            )
        assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
        assert exc_info.value.error.data == {"harnessCode": "session_busy"}


@pytest.mark.asyncio
async def test_target_close_session_releases_lock_for_reopen_in_same_or_other_process(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Closing a target session releases its FileSessionLock so another process can reopen it immediately."""
    _, _, workdir, _ = target_env

    async with _open_channel(process_services) as (client_a, _):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workdir), max_turns=1)
                ),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "turn 1")
        await client_a.request("session/stop", SessionStopParams(session_id=sid))

        # Keep channel A's HarnessProcess open so this tests close_session itself,
        # not channel teardown closing the host.
        other_services = ProcessServices.create()
        try:
            async with _open_channel(other_services) as (client_other, _):
                resumed = await client_other.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=sid,
                        agent_config=AgentConfig(cwd=str(workdir), max_turns=3),
                    ),
                )
                assert resumed["state"]["session"]["id"] == sid
                await _run_turn(client_other, sid, "turn 2 in other process")
                await client_other.request(
                    "session/stop", SessionStopParams(session_id=sid)
                )
        finally:
            await other_services.close()


@pytest.mark.asyncio
async def test_an_open_target_session_holds_vibes_lease_until_it_closes(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """An open target Session holds Vibe's lease, so other processes see it held."""
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "hello")
        held_while_open = held_session_ids(sessions_dir)
        await client.request("session/stop", SessionStopParams(session_id=sid))
        held_after_close = held_session_ids(sessions_dir)

    assert sid in held_while_open
    assert sid not in held_after_close


async def _switch_by_resume(
    client: AppServerClient, session_id: str, workdir: Path, stored_id: str
) -> str:
    del session_id
    resumed = await client.request(
        "session/resume",
        SessionResumeParams(
            session_id=stored_id, agent_config=AgentConfig(cwd=str(workdir))
        ),
    )
    return resumed["state"]["session"]["id"]


async def _switch_by_start(
    client: AppServerClient, session_id: str, workdir: Path, stored_id: str
) -> str:
    del session_id, stored_id
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
        )
    )
    return started.state.session.id


async def _switch_by_clear(
    client: AppServerClient, session_id: str, workdir: Path, stored_id: str
) -> str:
    del workdir, stored_id
    cleared = SessionHistoryClearResponse.model_validate(
        await client.request(
            "session/history/clear", SessionHistoryClearParams(session_id=session_id)
        )
    )
    return cleared.state.session.id


async def _switch_by_rewind(
    client: AppServerClient, session_id: str, workdir: Path, stored_id: str
) -> str:
    del workdir, stored_id
    read = SessionReadResponse.model_validate(
        await client.request("session/read", SessionReadParams(session_id=session_id))
    )
    user_entry_ids = [
        entry.id
        for entry in read.state.history or ()
        if entry.type == "message" and entry.role == "user"
    ]
    assert len(user_entry_ids) == 1, (
        f"expected one user message to rewind to, got {user_entry_ids}"
    )
    rewound = SessionRewindResponse.model_validate(
        await client.request(
            "session/rewind",
            SessionRewindParams(session_id=session_id, entry_id=user_entry_ids[0]),
        )
    )
    return rewound.state.session.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "switch",
    [
        pytest.param(_switch_by_resume, id="resume"),
        pytest.param(_switch_by_start, id="start"),
        pytest.param(_switch_by_clear, id="clear"),
        pytest.param(_switch_by_rewind, id="rewind-into-new-session"),
    ],
)
async def test_switching_away_from_a_target_session_lets_another_process_open_it(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    switch: Callable[[AppServerClient, str, Path, str], Any],
) -> None:
    """*Prepare*: A stored target Session B, and a channel that ran a Turn in target Session A.
    *Do*: Switch the channel away from A, open A in another process while the channel
        stays open, then switch the channel back to A.
    *Assert*: The switch releases A's lease at once, the other process resumes A and runs a
        Turn in it, and the channel then reopens A with that Turn in its history.
    """
    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        stored = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        stored_id = stored.state.session.id
        await _run_turn(client, stored_id, "stored")
        await client.request("session/stop", SessionStopParams(session_id=stored_id))

    other_services = ProcessServices.create()
    try:
        async with _open_channel(process_services) as (client, _):
            started = SessionStartResponse.model_validate(
                await client.request(
                    "session/start",
                    SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
                )
            )
            sid = started.state.session.id
            await _run_turn(client, sid, "first")
            held_before_switch = held_session_ids(sessions_dir)

            # Do
            switched_to = await switch(client, sid, workdir, stored_id)
            held_after_switch = held_session_ids(sessions_dir)
            async with _open_channel(other_services) as (client_other, _):
                resumed = await client_other.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                    ),
                )
                await _run_turn(client_other, sid, "in the other process")
                await client_other.request(
                    "session/stop", SessionStopParams(session_id=sid)
                )
            back = await client.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )
            held_after_switching_back = held_session_ids(sessions_dir)
            await _run_turn(client, sid, "back")
            history = SessionReadResponse.model_validate(
                await client.request("session/read", SessionReadParams(session_id=sid))
            ).state.history
    finally:
        await other_services.close()

    # Assert
    assert sid in held_before_switch
    assert switched_to != sid
    assert sid not in held_after_switch
    assert switched_to in held_after_switch
    assert resumed["state"]["session"]["id"] == sid
    assert back["state"]["session"]["id"] == sid
    assert sid in held_after_switching_back
    assert [
        block.text
        for entry in history or ()
        if entry.type == "message" and entry.role == "user"
        for block in entry.content
        if isinstance(block, TextContentBlock)
    ] == ["first", "in the other process", "back"]


@pytest.mark.asyncio
async def test_switching_away_from_a_target_session_a_follower_keeps_loaded_holds_it_until_it_unloads(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A stored target Session B, and a channel that ran a Turn in target
        Session A while a follower, such as a subagent, keeps A loaded.
    *Do*: Switch the channel to B, resume A from another process, end the follower and
        wait out the deferred unload, then resume A from the other process again.
    *Assert*: A stays held, and the other process is refused as busy, until the
        deferred unload; the other process then resumes A and runs a Turn in it.
    """
    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        stored = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        stored_id = stored.state.session.id
        await _run_turn(client, stored_id, "stored")
        await client.request("session/stop", SessionStopParams(session_id=stored_id))

    other_services = ProcessServices.create()
    try:
        async with _open_channel(process_services) as (client, _):
            started = SessionStartResponse.model_validate(
                await client.request(
                    "session/start",
                    SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
                )
            )
            sid = started.state.session.id
            await _run_turn(client, sid, "first")
            store = process_services.target_runtimes.for_storage_root(
                str(sessions_dir)
            )._store
            assert store is not None

            async with store._manager.following(sid):
                # Do
                switched_to = await _switch_by_resume(client, sid, workdir, stored_id)
                held_while_followed = held_session_ids(sessions_dir)
                async with _open_channel(other_services) as (client_other, _):
                    with pytest.raises(AppServerResponseError) as refused:
                        await client_other.request(
                            "session/resume",
                            SessionResumeParams(
                                session_id=sid,
                                agent_config=AgentConfig(cwd=str(workdir)),
                            ),
                        )
                deferred_unload = store._deferred_unloads.get(sid)
                assert deferred_unload is not None

            async with asyncio.timeout(10):
                await deferred_unload
            held_after_unload = held_session_ids(sessions_dir)
            async with _open_channel(other_services) as (client_other, _):
                resumed = await client_other.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                    ),
                )
                await _run_turn(client_other, sid, "in the other process")
                history = SessionReadResponse.model_validate(
                    await client_other.request(
                        "session/read", SessionReadParams(session_id=sid)
                    )
                ).state.history
                await client_other.request(
                    "session/stop", SessionStopParams(session_id=sid)
                )
    finally:
        await other_services.close()

    # Assert
    assert switched_to == stored_id
    assert sid in held_while_followed
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    # Vibe's lease refuses with its holder's details; the runtime's lock alone
    # would refuse with the same code but without them.
    assert refused.value.error.data == {
        "harnessCode": "session_busy",
        "details": {"session_id": sid, "process_id": os.getpid()},
    }
    assert sid not in held_after_unload
    assert resumed["state"]["session"]["id"] == sid
    assert [
        block.text
        for entry in history or ()
        if entry.type == "message" and entry.role == "user"
        for block in entry.content
        if isinstance(block, TextContentBlock)
    ] == ["first", "in the other process"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "saved"),
    [
        ("session/pin", {"pinned": True}, "pinnedAt"),
        ("session/archive", {"archived": True}, "archivedAt"),
        # Refused unless saved: an answer means it was.
        ("session/markAsUnseen", {}, None),
        ("session/move", {"project": {"kind": "none"}}, None),
    ],
    ids=["pin", "archive", "mark-unseen", "move"],
)
async def test_changing_a_switched_away_target_session_a_follower_keeps_loaded_uses_its_lease(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    method: str,
    params: dict[str, Any],
    saved: str | None,
) -> None:
    """*Prepare*: A stored target Session B, and a channel that ran a Turn in target
        Session A while a follower keeps A loaded.
    *Do*: Switch the channel to B, pin, archive, mark as unseen or move A from
        the same process, then resume A from another process.
    *Assert*: The change is saved rather than refused as open elsewhere; A stays
        held and the other process is still refused as busy.
    """
    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        stored = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        stored_id = stored.state.session.id
        await _run_turn(client, stored_id, "stored")
        await client.request("session/stop", SessionStopParams(session_id=stored_id))

    other_services = ProcessServices.create()
    try:
        async with _open_channel(process_services) as (client, _):
            started = SessionStartResponse.model_validate(
                await client.request(
                    "session/start",
                    SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
                )
            )
            sid = started.state.session.id
            await _run_turn(client, sid, "first")
            store = process_services.target_runtimes.for_storage_root(
                str(sessions_dir)
            )._store
            assert store is not None

            async with store._manager.following(sid):
                # Do
                await _switch_by_resume(client, sid, workdir, stored_id)
                changed = await client.request(method, {"sessionId": sid, **params})
                held_after_change = held_session_ids(sessions_dir)
                async with _open_channel(other_services) as (client_other, _):
                    with pytest.raises(AppServerResponseError) as refused:
                        await client_other.request(
                            "session/resume",
                            SessionResumeParams(
                                session_id=sid,
                                agent_config=AgentConfig(cwd=str(workdir)),
                            ),
                        )
    finally:
        await other_services.close()

    # Assert
    assert saved is None or changed[saved] is not None
    assert sid in held_after_change
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert refused.value.error.data == {
        "harnessCode": "session_busy",
        "details": {"session_id": sid, "process_id": os.getpid()},
    }


@pytest.mark.asyncio
async def test_an_idle_only_archive_refuses_a_switched_away_target_session_a_follower_keeps_loaded(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A stored target Session B, and a channel that ran a Turn in target
        Session A while a follower keeps A loaded.
    *Do*: Switch the channel to B, then archive A with ``requireIdle`` from the
        same process.
    *Assert*: The archive is refused as busy, and A stays unarchived and held.
    """
    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        stored_id, store = await _start_target_session(
            client, process_services, sessions_dir, workdir
        )
        await client.request("session/stop", SessionStopParams(session_id=stored_id))

    async with _open_channel(process_services) as (client, _):
        sid, store = await _start_target_session(
            client, process_services, sessions_dir, workdir
        )
        async with store._manager.following(sid):
            await _switch_by_resume(client, sid, workdir, stored_id)
            # Do
            with pytest.raises(AppServerResponseError) as refused:
                await client.request(
                    "session/archive",
                    {"sessionId": sid, "archived": True, "requireIdle": True},
                )
            held_after_refusal = held_session_ids(sessions_dir)
            listed = await client.request("session/list", {"includeArchived": True})

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    refusal = refused.value.error.data
    assert isinstance(refusal, dict)
    assert refusal["refusal"] == "busy"
    assert sid in held_after_refusal
    assert [
        item.get("archivedAt") for item in listed["items"] if item["id"] == sid
    ] == [None]


@pytest.mark.asyncio
async def test_a_lent_target_session_lease_outlasts_the_deferred_unload_until_given_back(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target Session a channel has open while a follower keeps it
        loaded.
    *Do*: Borrow its lease while the channel has it open; stop it and borrow the
        lease for a write to its files; end the follower and wait out the deferred
        unload; resume it from another process; give the lease back.
    *Assert*: The lease of an open Session is not lent. The lent lease keeps the
        Session held, and refuses the other process, after the unload; once given
        back, the Session is no longer held.
    """
    _, sessions_dir, workdir, _ = target_env
    other_services = ProcessServices.create()
    try:
        async with _open_channel(process_services) as (client, _):
            started = SessionStartResponse.model_validate(
                await client.request(
                    "session/start",
                    SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
                )
            )
            sid = started.state.session.id
            await _run_turn(client, sid, "first")
            store = process_services.target_runtimes.for_storage_root(
                str(sessions_dir)
            )._store
            assert store is not None

            async with store._manager.following(sid):
                # Do
                lent_while_open = await store.borrow_lease(sid)
                await client.request("session/stop", SessionStopParams(session_id=sid))
                lent = await store.borrow_lease(sid)
                deferred_unload = store._deferred_unloads.get(sid)
                assert deferred_unload is not None
        async with asyncio.timeout(10):
            await deferred_unload
        held_while_lent = held_session_ids(sessions_dir)
        async with _open_channel(other_services) as (client_other, _):
            with pytest.raises(AppServerResponseError) as refused:
                await client_other.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                    ),
                )
        await store.return_lease(sid)
        held_after_return = held_session_ids(sessions_dir)
    finally:
        await other_services.close()

    # Assert
    assert not lent_while_open
    assert lent
    assert sid in held_while_lent
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert sid not in held_after_return


@pytest.mark.asyncio
async def test_an_open_here_waits_for_a_write_that_borrowed_the_target_session_lease(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A closed target Session a follower keeps loaded, whose lease the
        store lent for a write to its files.
    *Do*: Resume it from this process, then give the lease back.
    *Assert*: The resume waits for the lease to be given back, then opens the
        Session.
    """
    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "first")
        store = process_services.target_runtimes.for_storage_root(
            str(sessions_dir)
        )._store
        assert store is not None

        async with store._manager.following(sid):
            await client.request("session/stop", SessionStopParams(session_id=sid))
            assert await store.borrow_lease(sid)
            async with _open_channel(process_services) as (client_again, _):
                # Do
                resume = asyncio.create_task(
                    client_again.request(
                        "session/resume",
                        SessionResumeParams(
                            session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                        ),
                    )
                )
                await asyncio.sleep(0.5)
                waited = not resume.done()
                await store.return_lease(sid)
                # Under the bounded wait: giving the lease back wakes the open.
                async with asyncio.timeout(2):
                    resumed = await resume

    # Assert
    assert waited
    assert resumed["state"]["session"]["id"] == sid


@pytest.mark.asyncio
async def test_an_open_here_is_refused_when_a_write_keeps_the_borrowed_lease_past_the_wait(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A closed target Session a follower keeps loaded, whose lease the
        store lent for a write to its files, and a short bound on the wait.
    *Do*: Resume it from this process without giving the lease back.
    *Assert*: The resume is refused as busy, naming this process.
    """
    monkeypatch.setattr(_target_session_store, "_MAINTENANCE_WAIT_SECONDS", 0.2)
    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "first")
        store = process_services.target_runtimes.for_storage_root(
            str(sessions_dir)
        )._store
        assert store is not None

        async with store._manager.following(sid):
            await client.request("session/stop", SessionStopParams(session_id=sid))
            assert await store.borrow_lease(sid)
            try:
                async with _open_channel(process_services) as (client_again, _):
                    # Do
                    with pytest.raises(AppServerResponseError) as refused:
                        await client_again.request(
                            "session/resume",
                            SessionResumeParams(
                                session_id=sid,
                                agent_config=AgentConfig(cwd=str(workdir)),
                            ),
                        )
            finally:
                await store.return_lease(sid)

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert refused.value.error.data == {
        "harnessCode": "session_busy",
        "details": {"session_id": sid, "process_id": os.getpid()},
    }


async def _start_target_session(
    client: AppServerClient,
    process_services: ProcessServices,
    sessions_dir: Path,
    workdir: Path,
) -> tuple[str, _target_session_store.TargetSessionStore]:
    """Start a target Session, run a Turn in it, and return it with its store."""
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
        )
    )
    sid = started.state.session.id
    await _run_turn(client, sid, "first")
    store = process_services.target_runtimes.for_storage_root(str(sessions_dir))._store
    assert store is not None
    return sid, store


@pytest.mark.asyncio
async def test_a_deferred_unload_that_fails_gives_up_the_target_session_lease(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session stopped while a follower keeps it loaded, and an
        unload that fails.
    *Do*: End the follower and wait out the deferred unload.
    *Assert*: The deferred unload fails, and the Session is no longer held.
    """
    _, sessions_dir, workdir, _ = target_env

    async def fail_unload(session_id: str) -> bool:
        raise RuntimeError(f"unload of {session_id} failed")

    async with _open_channel(process_services) as (client, _):
        sid, store = await _start_target_session(
            client, process_services, sessions_dir, workdir
        )
        with monkeypatch.context() as patch:
            async with store._manager.following(sid):
                await client.request("session/stop", SessionStopParams(session_id=sid))
                held_while_followed = held_session_ids(sessions_dir)
                deferred_unload = store._deferred_unloads.get(sid)
                assert deferred_unload is not None
                patch.setattr(store, "_unload_session", fail_unload)
            # Do
            with pytest.raises(RuntimeError, match="failed"):
                async with asyncio.timeout(10):
                    await deferred_unload
        held_after_failure = held_session_ids(sessions_dir)

    # Assert
    assert sid in held_while_followed
    assert sid not in held_after_failure


@pytest.mark.asyncio
async def test_closing_the_target_store_waits_for_a_lease_release_a_deferred_unload_started(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session stopped while a follower keeps it loaded, and a
        lease release that blocks until let go.
    *Do*: End the follower so the deferred unload starts releasing the lease,
        close the store, then let the release go.
    *Assert*: The close waits for the release it cancelled, and the Session is
        no longer held once the close returns.
    """
    _, sessions_dir, workdir, _ = target_env
    releasing = threading.Event()
    let_go = threading.Event()
    release = _target_session_store.SessionLease.release

    def blocked_release(lease: _target_session_store.SessionLease) -> None:
        releasing.set()
        let_go.wait(10)
        release(lease)

    async with _open_channel(process_services) as (client, _):
        sid, store = await _start_target_session(
            client, process_services, sessions_dir, workdir
        )
        async with store._manager.following(sid):
            await client.request("session/stop", SessionStopParams(session_id=sid))
            monkeypatch.setattr(
                _target_session_store.SessionLease, "release", blocked_release
            )
    try:
        assert await asyncio.to_thread(releasing.wait, 10)
        # Do
        closing = asyncio.create_task(store.close())
        done, _ = await asyncio.wait({closing}, timeout=1)
        closed_before_release = bool(done)
    finally:
        let_go.set()
    async with asyncio.timeout(10):
        await closing
    held_after_close = held_session_ids(sessions_dir)

    # Assert
    assert not closed_before_release
    assert sid not in held_after_close


@pytest.mark.asyncio
async def test_a_target_open_that_fails_after_loading_keeps_the_lease_until_the_deferred_unload(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A stored target Session, and a resume that fails after loading
        it, once a follower keeps it loaded.
    *Do*: Resume it, resume it from another process, end the follower and wait
        out the deferred unload, then resume it from the other process again.
    *Assert*: The Session stays held, and the other process is refused as busy,
        until the deferred unload; the other process then resumes it.
    """
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )

    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        sid, store = await _start_target_session(
            client, process_services, sessions_dir, workdir
        )
        await client.request("session/stop", SessionStopParams(session_id=sid))

    other_services = ProcessServices.create()
    try:
        async with AsyncExitStack() as follower:

            async def fail_prepare(
                _self: object, _backend: object, restore_coro: Any, **_kwargs: object
            ) -> None:
                restore_coro.close()
                await follower.enter_async_context(store._manager.following(sid))
                raise RuntimeError("prepare failed")

            async with _open_channel(process_services) as (client, _):
                with monkeypatch.context() as patch:
                    patch.setattr(
                        UnifiedHarnessBackendHostAdapter,
                        "_prepare_opened_backend",
                        fail_prepare,
                    )
                    # Do
                    with pytest.raises(AppServerResponseError):
                        await client.request(
                            "session/resume",
                            SessionResumeParams(
                                session_id=sid,
                                agent_config=AgentConfig(cwd=str(workdir)),
                            ),
                        )
            held_after_failure = held_session_ids(sessions_dir)
            async with _open_channel(other_services) as (client_other, _):
                with pytest.raises(AppServerResponseError) as refused:
                    await client_other.request(
                        "session/resume",
                        SessionResumeParams(
                            session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                        ),
                    )
            deferred_unload = store._deferred_unloads.get(sid)
            assert deferred_unload is not None
        async with asyncio.timeout(10):
            await deferred_unload
        held_after_unload = held_session_ids(sessions_dir)
        async with _open_channel(other_services) as (client_other, _):
            resumed = await client_other.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )
            await client_other.request(
                "session/stop", SessionStopParams(session_id=sid)
            )
    finally:
        await other_services.close()

    # Assert
    assert sid in held_after_failure
    assert refused.value.error.data == {
        "harnessCode": "session_busy",
        "details": {"session_id": sid, "process_id": os.getpid()},
    }
    assert sid not in held_after_unload
    assert resumed["state"]["session"]["id"] == sid


@pytest.mark.asyncio
async def test_deleting_a_target_session_a_follower_keeps_loaded_gives_up_its_lease(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target Session stopped while a follower keeps it loaded.
    *Do*: Delete it from another channel while the follower still keeps it
        loaded.
    *Assert*: The deferred unload is cancelled, and the Session is no longer
        held.
    """
    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        sid, store = await _start_target_session(
            client, process_services, sessions_dir, workdir
        )
        async with store._manager.following(sid):
            await client.request("session/stop", SessionStopParams(session_id=sid))
            held_while_followed = held_session_ids(sessions_dir)
            deferred_unload = store._deferred_unloads.get(sid)
            assert deferred_unload is not None
            async with _open_channel(process_services) as (client_again, _):
                # Do
                await client_again.request(
                    "session/delete", SessionDeleteParams(session_id=sid)
                )
            held_after_delete = held_session_ids(sessions_dir)

    # Assert
    assert sid in held_while_followed
    assert deferred_unload.cancelled()
    assert sid not in held_after_delete


@pytest.mark.asyncio
async def test_deleting_a_target_session_keeps_a_lent_lease_until_given_back(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target Session stopped while a follower keeps it loaded, whose
        lease the store lent for a write to its files, and unloaded since.
    *Do*: Delete it from another channel, then give the lease back.
    *Assert*: The Session stays held until the lease is given back.
    """
    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        sid, store = await _start_target_session(
            client, process_services, sessions_dir, workdir
        )
        async with store._manager.following(sid):
            await client.request("session/stop", SessionStopParams(session_id=sid))
            assert await store.borrow_lease(sid)
            deferred_unload = store._deferred_unloads.get(sid)
            assert deferred_unload is not None
        async with asyncio.timeout(10):
            await deferred_unload
        async with _open_channel(process_services) as (client_again, _):
            # Do
            await client_again.request(
                "session/delete", SessionDeleteParams(session_id=sid)
            )
        held_after_delete = held_session_ids(sessions_dir)
        await store.return_lease(sid)
        held_after_return = held_session_ids(sessions_dir)

    # Assert
    assert sid in held_after_delete
    assert sid not in held_after_return


@pytest.mark.asyncio
async def test_closing_the_target_store_gives_up_a_lent_lease(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target Session stopped while a follower keeps it loaded, whose
        lease the store lent for a write to its files.
    *Do*: Close the store, then give the lease back.
    *Assert*: The Session is no longer held once the close returns, and giving
        the lease back afterwards succeeds.
    """
    _, sessions_dir, workdir, _ = target_env
    async with _open_channel(process_services) as (client, _):
        sid, store = await _start_target_session(
            client, process_services, sessions_dir, workdir
        )
        async with store._manager.following(sid):
            await client.request("session/stop", SessionStopParams(session_id=sid))
            assert await store.borrow_lease(sid)
    # Do
    await store.close()
    held_after_close = held_session_ids(sessions_dir)
    await store.return_lease(sid)

    # Assert
    assert sid not in held_after_close
    assert sid not in held_session_ids(sessions_dir)


@pytest.mark.asyncio
async def test_a_closed_target_session_write_waits_for_a_lease_release_under_way_here(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A stopped target Session whose lease file this process holds
        under the store's lock of the Session, as a close does while it
        releases the lease.
    *Do*: Pin it from another channel, then end the release.
    *Assert*: The pin waits for the release, then is saved rather than refused
        as open in another process.
    """
    _, sessions_dir, workdir, _ = target_env
    holding = asyncio.Event()
    let_go = asyncio.Event()
    async with _open_channel(process_services) as (client, _):
        sid, store = await _start_target_session(
            client, process_services, sessions_dir, workdir
        )
        await client.request("session/stop", SessionStopParams(session_id=sid))
        held_after_stop = held_session_ids(sessions_dir)

        async def release_under_way() -> None:
            async with store._session_lock(sid):
                lease = _target_session_store.SessionLease(store._sessions.parent, sid)
                lease.acquire()
                holding.set()
                await let_go.wait()
                lease.release()

        releasing = asyncio.create_task(release_under_way())
        await holding.wait()
        async with _open_channel(process_services) as (client_again, _):
            # Do
            pin = asyncio.create_task(
                client_again.request("session/pin", {"sessionId": sid, "pinned": True})
            )
            await asyncio.sleep(0.3)
            waited = not pin.done()
            let_go.set()
            await releasing
            async with asyncio.timeout(5):
                pinned = await pin

    # Assert
    assert sid not in held_after_stop
    assert waited
    assert pinned["pinnedAt"] is not None


@pytest.mark.asyncio
async def test_resuming_the_target_session_a_channel_has_open_keeps_its_lease(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A channel that ran a Turn in target Session A.
    *Do*: Resume A on the same channel, then resume A from another process.
    *Assert*: The reopen keeps A's lease while the old adapter closes, so the other
        process is refused as busy, and the channel runs a Turn in A after the reopen.
    """
    _, sessions_dir, workdir, _ = target_env
    other_services = ProcessServices.create()
    try:
        async with _open_channel(process_services) as (client, _):
            started = SessionStartResponse.model_validate(
                await client.request(
                    "session/start",
                    SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
                )
            )
            sid = started.state.session.id
            await _run_turn(client, sid, "first")

            # Do
            reopened = await client.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )
            held_after_reopen = held_session_ids(sessions_dir)
            async with _open_channel(other_services) as (client_other, _):
                with pytest.raises(AppServerResponseError) as refused:
                    await client_other.request(
                        "session/resume",
                        SessionResumeParams(
                            session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                        ),
                    )
            await _run_turn(client, sid, "after the reopen")
            history = SessionReadResponse.model_validate(
                await client.request("session/read", SessionReadParams(session_id=sid))
            ).state.history
    finally:
        await other_services.close()

    # Assert
    assert reopened["state"]["session"]["id"] == sid
    assert sid in held_after_reopen
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert refused.value.error.data == {
        "harnessCode": "session_busy",
        "details": {"session_id": sid, "process_id": os.getpid()},
    }
    assert [
        block.text
        for entry in history or ()
        if entry.type == "message" and entry.role == "user"
        for block in entry.content
        if isinstance(block, TextContentBlock)
    ] == ["first", "after the reopen"]


@pytest.mark.asyncio
async def test_a_target_session_another_process_leases_is_refused_as_busy(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """A resume of a target Session whose lease another process holds is
    refused as busy, and succeeds once that process lets go.
    """
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "hello")
        await client.request("session/stop", SessionStopParams(session_id=sid))

    other_process = SessionLease(sessions_dir, sid).acquire()
    try:
        async with _open_channel(process_services) as (client, _):
            with pytest.raises(AppServerResponseError) as refused:
                await client.request(
                    "session/resume", SessionResumeParams(session_id=sid)
                )
    finally:
        other_process.release()
    async with _open_channel(process_services) as (client, _):
        resumed = await client.request(
            "session/resume", SessionResumeParams(session_id=sid)
        )

    # As a local Session's refusal, naming the process that holds it.
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert refused.value.error.data == {
        "harnessCode": "session_busy",
        "details": {"session_id": sid, "process_id": os.getpid()},
    }
    assert resumed["state"]["session"]["id"] == sid


@pytest.mark.asyncio
async def test_a_target_open_the_runtime_refuses_lets_go_of_the_lease(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """A resume the runtime's own lock refuses, as when an older app server
    holds the Session without the lease, does not keep the lease.
    """
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "hello")
        await client.request("session/stop", SessionStopParams(session_id=sid))

    runtime_lock = FileSessionLock(sessions_dir / "unified" / sid / TARGET_JOURNAL)
    assert runtime_lock.acquire()
    try:
        async with _open_channel(process_services) as (client, _):
            with pytest.raises(AppServerResponseError) as refused:
                await client.request(
                    "session/resume", SessionResumeParams(session_id=sid)
                )
            held_after_refusal = held_session_ids(sessions_dir)
    finally:
        runtime_lock.release()

    assert refused.value.error.data == {"harnessCode": "session_busy"}
    assert sid not in held_after_refusal


@pytest.mark.asyncio
async def test_a_target_open_waits_out_a_maintenance_pass(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """A resume during a maintenance pass that holds the Session's lease waits
    for the pass and opens, as a local Session's does.
    """
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "hello")
        await client.request("session/stop", SessionStopParams(session_id=sid))

    maintenance = SessionLease(sessions_dir, "process-output-cleanup").acquire()
    session_lease = SessionLease(sessions_dir, sid).acquire()

    async def end_the_pass() -> None:
        await asyncio.sleep(1)
        session_lease.release()
        maintenance.release()

    async with _open_channel(process_services) as (client, _):
        ending = asyncio.create_task(end_the_pass())
        resumed = await client.request(
            "session/resume", SessionResumeParams(session_id=sid)
        )
        await ending

    assert resumed["state"]["session"]["id"] == sid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "left_meanwhile"),
    [
        ("session/rename", {"title": "Renamed while closed"}, False),
        ("session/archive", {"archived": True}, False),
        # Still held here when the rename starts, gone once it locks it.
        ("session/rename", {"title": "Renamed while closed"}, True),
    ],
)
async def test_a_target_open_elsewhere_waits_out_a_closed_rename_or_archive(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    params: dict[str, object],
    left_meanwhile: bool,
) -> None:
    """A resume in another process while a closed rename or archive holds the
    Session waits for it and opens, rather than being refused as busy.
    """
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "hello")
        await client.request("session/stop", SessionStopParams(session_id=sid))

    # The change holds the Session's lock, writing its catalog, until let go.
    holding, let_go = asyncio.Event(), asyncio.Event()
    record_type = _target_session_store.LocalSessionRecord
    write = record_type.request

    async def held_write(record: Any, procedure: str, *args: Any) -> Any:
        result = await write(record, procedure, *args)
        if procedure in {"app_server/catalog/rename", "app_server/catalog/archive"}:
            holding.set()
            await let_go.wait()
        return result

    monkeypatch.setattr(record_type, "request", held_write)
    if left_meanwhile:
        store = process_services.target_runtimes.for_storage_root(str(sessions_dir))
        assert store._store is not None
        manager = store._store._manager
        listed = manager.listed_session_ids
        checks = iter([{sid}])
        monkeypatch.setattr(
            manager, "listed_session_ids", lambda: next(checks, None) or listed()
        )
    other_services = ProcessServices.create()
    try:
        async with (
            _open_channel(process_services) as (changer, _),
            _open_channel(other_services) as (resumer, _),
        ):
            change = asyncio.create_task(
                changer.request(method, {"sessionId": sid, **params})
            )
            await holding.wait()
            resume = asyncio.create_task(
                resumer.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                    ),
                )
            )
            await asyncio.sleep(0.5)
            resumed_early = resume.done()
            let_go.set()
            await change
            resumed = await resume
    finally:
        await other_services.close()

    assert not resumed_early
    assert resumed["state"]["session"]["id"] == sid
    if method == "session/rename":
        assert resumed["state"]["session"]["title"] == "Renamed while closed"


@pytest.mark.asyncio
async def test_a_rename_of_an_open_target_session_does_not_wait_for_maintenance(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Renaming a Session open here binds nothing, so a maintenance pass in
    another process does not hold it up.
    """
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "hello")
        maintenance = SessionLease(sessions_dir, "process-output-cleanup").acquire()
        try:
            async with asyncio.timeout(5):
                renamed = await client.request(
                    "session/rename", {"sessionId": sid, "title": "Renamed while open"}
                )
        finally:
            maintenance.release()

    assert renamed["title"] == "Renamed while open"


@pytest.mark.asyncio
async def test_a_closed_rename_waits_out_another_closed_change(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A closed rename waits for the maintenance lease that another process's
    closed rename or archive, of any Session, holds, however long it takes,
    rather than being refused busy: it holds nothing while it waits.
    """
    _, sessions_dir, workdir, _ = target_env
    monkeypatch.setattr(_target_session_store, "_MAINTENANCE_WAIT_SECONDS", 0.2)

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "hello")
        await client.request("session/stop", SessionStopParams(session_id=sid))

    other_change = SessionLease(sessions_dir, "process-output-cleanup").acquire()
    try:
        async with _open_channel(process_services) as (client, _):
            rename = asyncio.create_task(
                client.request(
                    "session/rename", {"sessionId": sid, "title": "Renamed after"}
                )
            )
            await asyncio.sleep(0.5)
            waited = not rename.done()
            other_change.release()
            async with asyncio.timeout(10):
                renamed = await rename
    finally:
        other_change.release()

    assert waited
    assert renamed["title"] == "Renamed after"


@pytest.mark.asyncio
async def test_a_target_open_stops_waiting_for_a_maintenance_pass_that_does_not_end(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resume refuses the Session as busy once a maintenance pass outlasts
    its wait: the open holds the Session's store lock, which a holder of the
    maintenance lease may itself wait on.
    """
    _, sessions_dir, workdir, _ = target_env
    monkeypatch.setattr(_target_session_store, "_MAINTENANCE_WAIT_SECONDS", 0.2)

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "hello")
        await client.request("session/stop", SessionStopParams(session_id=sid))

    maintenance = SessionLease(sessions_dir, "process-output-cleanup").acquire()
    session_lease = SessionLease(sessions_dir, sid).acquire()
    try:
        async with _open_channel(process_services) as (client, _):
            with pytest.raises(AppServerResponseError) as refused:
                async with asyncio.timeout(10):
                    await client.request(
                        "session/resume", SessionResumeParams(session_id=sid)
                    )
    finally:
        session_lease.release()
        maintenance.release()

    data = refused.value.error.data
    assert isinstance(data, dict)
    assert data["harnessCode"] == "session_busy"


@pytest.mark.asyncio
async def test_target_only_channels_create_zero_local_harness_hosts(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Target session channels create 0 local Hosts; a listing channel creates at most 1."""
    from vibe.app_server.protocol import SessionListParams

    _, _, workdir, _ = target_env
    local_host_creations = 0
    real_create = _runtime.create_experimental_harness_host

    def counting_create(*args: Any, **kwargs: Any) -> object:
        nonlocal local_host_creations
        local_host_creations += 1
        return real_create(*args, **kwargs)

    monkeypatch.setattr(_runtime, "create_experimental_harness_host", counting_create)

    async with (
        _open_channel(process_services) as (catalogue, proc_cat),
        _open_channel(process_services) as (client_1, proc_1),
        _open_channel(process_services) as (client_2, proc_2),
    ):
        s1 = SessionStartResponse.model_validate(
            await client_1.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        s2 = SessionStartResponse.model_validate(
            await client_2.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        await _run_turn(client_1, s1.state.session.id, "hi 1")
        await _run_turn(client_2, s2.state.session.id, "hi 2")
        assert proc_cat._experimental_harness_host is None
        assert proc_1._experimental_harness_host is None
        assert proc_2._experimental_harness_host is None
        assert local_host_creations == 0

        # Listing sweeps unified storage via the local Host on the listing channel only.
        await catalogue.request("session/list", SessionListParams(cwd=str(workdir)))
        assert proc_cat._experimental_harness_host is not None
        assert proc_1._experimental_harness_host is None
        assert proc_2._experimental_harness_host is None
        assert local_host_creations == 1

    async with _open_channel(process_services) as (client_3, proc_3):
        await client_3.request(
            "session/resume", SessionResumeParams(session_id=s1.state.session.id)
        )
        await _run_turn(client_3, s1.state.session.id, "resumed")
        assert proc_3._experimental_harness_host is None
        assert local_host_creations == 1


@pytest.mark.asyncio
async def test_target_session_skips_local_only_context_discovery_on_start_and_resume(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Target sessions build target-runtime context on start and resume."""
    vibe_home, sessions_dir, workdir, server = target_env
    seen_runtime_types: list[str | None] = []
    original_build = HarnessProcess.build_unified_session_context

    async def spy_build(self: HarnessProcess, *args: Any, **kwargs: Any) -> Any:
        seen_runtime_types.append(kwargs.get("runtime_type"))
        return await original_build(self, *args, **kwargs)

    monkeypatch.setattr(HarnessProcess, "build_unified_session_context", spy_build)

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "start turn")

    # Turn the opt-in flag OFF: resuming the saved target session must STILL
    # route to target (ADR 0020) and build target-runtime context.
    _write_config(vibe_home, sessions_dir, port=server.port, target_runtime=False)
    async with _open_channel(process_services) as (client, _):
        await client.request("session/resume", SessionResumeParams(session_id=sid))
        await _run_turn(client, sid, "resume turn")

    assert seen_runtime_types
    assert "local" not in seen_runtime_types
    assert seen_runtime_types[-1] == "target"


@pytest.mark.asyncio
async def test_resuming_local_session_with_target_flag_on_still_builds_local_context(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Saved local sessions stay local and build full local context even when target opt-in is on."""
    vibe_home, sessions_dir, workdir, server = target_env
    _write_config(vibe_home, sessions_dir, port=server.port, target_runtime=False)

    async with _open_channel(process_services) as (client, proc):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "local turn")
        assert proc._experimental_harness_host is not None

    # Turn target opt-in ON, then resume the saved local session:
    _write_config(vibe_home, sessions_dir, port=server.port, target_runtime=True)
    plugin_calls = 0
    real_build_plugins = HarnessProcess._build_plugins

    async def track_plugins(self: HarnessProcess, *args: Any, **kwargs: Any) -> Any:
        nonlocal plugin_calls
        plugin_calls += 1
        return await real_build_plugins(self, *args, **kwargs)

    monkeypatch.setattr(HarnessProcess, "_build_plugins", track_plugins)

    async with _open_channel(process_services) as (client, proc):
        await client.request("session/resume", SessionResumeParams(session_id=sid))
        assert proc._experimental_harness_host is not None
        assert plugin_calls >= 1


@pytest.mark.asyncio
async def test_switch_away_then_resume_isolates_budgets_and_credentials(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Switching away on Channel A and resuming on Channel B neither leaks credentials nor bleeds/bypasses budgets."""
    _, sessions_dir, workdir, server = target_env

    def respond(_req: _RecordedRequest) -> tuple[str, int, int]:
        return ("ok", 150, 100)

    server.responder = respond

    # 1. Exhaust A's 200-token budget, switch away, resume unlimited on B -> B succeeds.
    async with _open_channel(process_services) as (client_a, _):
        s1 = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workdir), max_session_tokens=200)
                ),
            )
        )
        sid_budget = s1.state.session.id
        await _run_turn(client_a, sid_budget, "spend A budget")
        await client_a.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
        )

        async with _open_channel(process_services) as (client_b, _):
            await client_b.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid_budget, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )
            await _run_turn(client_b, sid_budget, "run unlimited on B")
            read_b = SessionReadResponse.model_validate(
                await client_b.request(
                    "session/read", SessionReadParams(session_id=sid_budget)
                )
            )
            assert read_b.state.turns is not None
            assert read_b.state.turns[-1].status.value == "completed"

    # 2. Start unlimited on A, switch away, resume with 200-token budget on B -> B's budget enforces.
    async with _open_channel(process_services) as (client_a, _):
        s2 = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid_nobudget = s2.state.session.id
        await _run_turn(client_a, sid_nobudget, "initial without budget")
        await client_a.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
        )

        async with _open_channel(process_services) as (client_b, _):
            await client_b.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid_nobudget,
                    agent_config=AgentConfig(cwd=str(workdir), max_session_tokens=200),
                ),
            )
            await _run_turn(client_b, sid_nobudget, "spend 250 on B")
            await _run_turn(client_b, sid_nobudget, "exceed B budget")
            read_b2 = SessionReadResponse.model_validate(
                await client_b.request(
                    "session/read", SessionReadParams(session_id=sid_nobudget)
                )
            )
            assert read_b2.state.turns is not None
            assert read_b2.state.turns[-1].status.value == "interrupted"

    # 3. Start with secret-A on A, switch away, delete target/provider, resume on B -> never sends secret-A.
    server.requests.clear()
    async with _open_channel(
        process_services, credentials={"MISTRAL_API_KEY": "secret-A"}
    ) as (client_a, _):
        s3 = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid_cred = s3.state.session.id
        await _run_turn(client_a, sid_cred, "turn on A")
        await client_a.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
        )
        (sessions_dir / "unified" / sid_cred / "target" / "provider").unlink()
        seen_before = len(server.requests)
        async with _open_channel(
            process_services, credentials={"MISTRAL_API_KEY": "secret-B"}
        ) as (client_b, _):
            await client_b.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid_cred, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )
            await _run_turn(client_b, sid_cred, "turn on B without provider file")
        new_requests = server.requests[seen_before:]
        assert new_requests
        for req in new_requests:
            assert req.headers.get("authorization") != "Bearer secret-A"

    # 4. Reverse direction: start with static env key (no provider_credentials), switch away, resume on B with secret-B -> sends secret-B.
    server.requests.clear()
    async with _open_channel(
        process_services, credentials={"MISTRAL_API_KEY": "secret-A"}
    ) as (client_a, _):
        s4 = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid_rev = s4.state.session.id
        await _run_turn(client_a, sid_rev, "seed rev")
    # Reopen without provider file (binds provider_credentials=None), switch away, restore provider file, resume with secret-B.
    provider_file = sessions_dir / "unified" / sid_rev / "target" / "provider"
    saved_provider = provider_file.read_text(encoding="utf-8")
    provider_file.unlink()
    async with _open_channel(process_services) as (client_static, _):
        await client_static.request(
            "session/resume",
            SessionResumeParams(
                session_id=sid_rev, agent_config=AgentConfig(cwd=str(workdir))
            ),
        )
        await _run_turn(client_static, sid_rev, "turn static")
        await client_static.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
        )
        provider_file.write_text(saved_provider, encoding="utf-8")
        seen_before = len(server.requests)
        async with _open_channel(
            process_services, credentials={"MISTRAL_API_KEY": "secret-B"}
        ) as (client_b, _):
            await client_b.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid_rev, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )
            await _run_turn(client_b, sid_rev, "turn with secret-B")
        new_requests = server.requests[seen_before:]
        assert new_requests
        assert all(
            req.headers.get("authorization") == "Bearer secret-B"
            for req in new_requests
        )


@pytest.mark.asyncio
async def test_another_channel_cannot_delete_an_open_target_session(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Channel B cannot delete a target session currently open on Channel A."""
    _, _, workdir, _ = target_env

    async with (
        _open_channel(process_services) as (client_a, _),
        _open_channel(process_services) as (client_b, _),
    ):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "keep me alive")

        with pytest.raises(AppServerResponseError) as exc_info:
            await client_b.request(
                "session/delete", SessionDeleteParams(session_id=sid)
            )
        assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
        assert exc_info.value.error.data == {"harnessCode": "session_busy"}

        await _run_turn(client_a, sid, "still alive")


@pytest.mark.asyncio
async def test_concurrent_close_and_resume_on_shared_target_store(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Racing Channel A close against Channel B resume never corrupts Channel B's open."""
    _, _, workdir, _ = target_env

    async with (
        _open_channel(process_services) as (client_a, _),
        _open_channel(process_services) as (client_b, _),
    ):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "before race")

        stop_task = asyncio.create_task(
            client_a.request("session/stop", SessionStopParams(session_id=sid))
        )
        resume_task = asyncio.create_task(
            client_b.request("session/resume", SessionResumeParams(session_id=sid))
        )
        stop_res, resume_res = await asyncio.gather(
            stop_task, resume_task, return_exceptions=True
        )
        assert not isinstance(stop_res, BaseException)
        if isinstance(resume_res, AppServerResponseError):
            assert resume_res.error.code is ProtocolErrorCode.CONFLICT
            await client_b.request(
                "session/resume", SessionResumeParams(session_id=sid)
            )
        else:
            assert not isinstance(resume_res, BaseException)
        await _run_turn(client_b, sid, "after race")


@pytest.mark.asyncio
async def test_ephemeral_target_channels_do_not_leak_hosts_in_process_services(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Target sessions with session_logging disabled stay channel-owned and never accumulate in ProcessServices."""
    vibe_home, sessions_dir, workdir, server = target_env
    config_text = (
        'active_model = "test-model"\n'
        "experimental_target_runtime = true\n"
        "enable_telemetry = false\n"
        "enable_otel = false\n"
        "\n"
        "[session_logging]\n"
        "enabled = false\n"
        f'save_dir = "{sessions_dir.as_posix()}"\n'
        "generate_titles = false\n"
        "\n"
        "[[providers]]\n"
        'name = "mistral"\n'
        f'api_base = "http://127.0.0.1:{server.port}/v1"\n'
        'api_key_env_var = "MISTRAL_API_KEY"\n'
        'backend = "mistral"\n'
        "\n"
        "[[models]]\n"
        'name = "fake-model"\n'
        'provider = "mistral"\n'
        'alias = "test-model"\n'
        "max_context_length = 128000\n"
    )
    (vibe_home / "config.toml").write_text(config_text, encoding="utf-8")

    for i in range(2):
        async with _open_channel(process_services) as (client, _):
            started = SessionStartResponse.model_validate(
                await client.request(
                    "session/start",
                    SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
                )
            )
            await _run_turn(client, started.state.session.id, f"ephemeral {i}")
            host_adapter = next(iter(process_services.open_sessions._hosts))
            throwaway = getattr(host_adapter, "_throwaway_target_runtimes", None)
            assert throwaway is not None
            assert throwaway._http_pool is process_services.http_pool

    assert process_services.target_runtimes._hosts == {}


@pytest.mark.asyncio
async def test_pending_storage_root_wins_over_earlier_pending_read_context(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """Updating storage root while local Host is uninitialized must not be shadowed by an earlier read context."""
    import gc
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import weakref

    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedReadContext,
        adapt_harness_host,
    )

    configured_roots: list[str] = []
    fake_host = MagicMock()
    fake_host.configure_storage.side_effect = configured_roots.append

    adapter = adapt_harness_host(
        None,
        MagicMock(),
        host_factory=lambda: fake_host,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )

    class _Orchestrator:
        pass

    dir1 = str(tmp_path / "dir1")
    dir2 = str(tmp_path / "dir2")
    orchestrator = _Orchestrator()
    orchestrator_ref = weakref.ref(orchestrator)
    read_ctx = UnifiedReadContext(
        storage_root=dir1,
        config_orchestrator=orchestrator,  # type: ignore[arg-type]
        harness_files=SimpleNamespace(),  # type: ignore[arg-type]
        legacy_source_loader=MagicMock(),
        legacy_source_resolver=MagicMock(),
        build_agents=MagicMock(),
    )
    adapter._configure_read_host(read_ctx)
    del read_ctx, orchestrator
    gc.collect()
    assert orchestrator_ref() is None
    adapter._configure_storage_root(dir2)
    _ = adapter._host
    assert configured_roots == [dir2]


@pytest.mark.asyncio
async def test_local_host_shutdown_failure_still_closes_target_sessions(
    process_services: ProcessServices,
) -> None:
    """A failure shutting down the local Host must not skip closing target sessions on the same channel."""
    from unittest.mock import AsyncMock, MagicMock

    from vibe.app_server._unified_harness_backend_adapter import adapt_harness_host

    failing_local = MagicMock()
    failing_local.shutdown = AsyncMock(side_effect=RuntimeError("local boom"))
    fake_target_host = MagicMock()
    fake_target_host.runtime_type = "target"
    fake_target_host.close_session = AsyncMock()
    fake_target_adapter = MagicMock()
    fake_target_adapter.runtime_host = fake_target_host
    fake_target_adapter._session = MagicMock()
    fake_target_adapter.shutdown = AsyncMock()
    fake_target_adapter._cancel_deferred_setup_task = AsyncMock()
    fake_target_adapter._held_worktrees.return_value = ()
    fake_target_adapter._relocation_trust_root = None

    host_adapter = adapt_harness_host(
        failing_local,
        MagicMock(),
        target_runtimes=process_services.target_runtimes,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )
    host_adapter._adapters["t1"] = fake_target_adapter
    with pytest.raises(BaseExceptionGroup):
        await host_adapter.shutdown()
    fake_target_host.close_session.assert_awaited_once_with(
        fake_target_adapter._session
    )


@pytest.mark.asyncio
async def test_continue_target_session_skips_local_only_context_discovery(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """session/continue on a saved target session builds target-runtime context."""
    _, _, workdir, _ = target_env

    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "seed for continue")

    seen_runtime_types: list[str | None] = []
    original_build = HarnessProcess.build_unified_session_context

    async def spy_build(self: HarnessProcess, *args: Any, **kwargs: Any) -> Any:
        seen_runtime_types.append(kwargs.get("runtime_type"))
        return await original_build(self, *args, **kwargs)

    monkeypatch.setattr(HarnessProcess, "build_unified_session_context", spy_build)
    from vibe.app_server import _unified_harness_backend_adapter as adapter_mod

    async def pick_target(*_args: Any, **_kwargs: Any) -> str:
        return sid

    monkeypatch.setattr(adapter_mod, "continue_target", pick_target)

    async with _open_channel(process_services) as (client, _):
        continued = await client.request(
            "session/continue",
            SessionContinueParams(agent_config=AgentConfig(cwd=str(workdir))),
        )
        assert continued["state"]["session"]["id"] == sid
        await _run_turn(client, sid, "after continue")

    assert seen_runtime_types
    assert all(rt == "target" for rt in seen_runtime_types)


@pytest.mark.asyncio
async def test_failed_same_owner_reopen_preserves_live_session_credentials(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed same-channel reopen must restore the live session's credentials and bindings."""
    _, sessions_dir, workdir, server = target_env

    async with _open_channel(
        process_services, credentials={"MISTRAL_API_KEY": "secret-live"}
    ) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "turn 1")

        host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
        store = host._store
        assert store is not None

        async def fail_learn(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("transient read failure")

        monkeypatch.setattr(store, "_learn_left_turn", fail_learn)
        with pytest.raises(AppServerResponseError):
            await client.request("session/resume", SessionResumeParams(session_id=sid))

        seen_before = len(server.requests)
        await _run_turn(client, sid, "turn 2 after failed reopen")
        new_requests = [
            req
            for req in server.requests[seen_before:]
            if req.path.endswith("/chat/completions")
        ]
        assert new_requests
        assert all(
            req.headers.get("authorization") == "Bearer secret-live"
            for req in new_requests
        )


@pytest.mark.asyncio
async def test_continue_without_read_context_configures_storage_when_target_flag_on(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """session/continue without build_read_context still configures local host storage when target flag is on."""
    from vibe.app_server._unified_harness_backend_adapter import adapt_harness_host

    _, sessions_dir, workdir, _ = target_env
    # Create a saved local session first so host.list finds it.
    vibe_home, _, _, server = target_env
    _write_config(vibe_home, sessions_dir, port=server.port, target_runtime=False)
    async with _open_channel(process_services) as (client, _):
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "local seed")

    # Turn target flag ON and call continue_latest on an adapter without build_read_context.
    _write_config(vibe_home, sessions_dir, port=server.port, target_runtime=True)
    process = HarnessProcess(
        HarnessFilesManager(sources=("user",)), services=process_services
    )
    adapter = adapt_harness_host(
        None,
        as_runtime_context_builder(process.build_unified_session_context),
        host_factory=process._local_harness_host,
        target_runtimes=process_services.target_runtimes,
        build_read_context=None,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )
    try:
        result = await adapter.continue_latest(
            SessionContinueParams(agent_config=AgentConfig(cwd=str(workdir)))
        )
        assert result.backend.session_id == sid
    finally:
        await adapter.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_pins_load_failure_during_resume_rolls_back_owner_and_allows_other_channel(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure or cancellation in TargetSessionPins.load must not leak _owners on the shared store."""
    from vibe.app_server._target_session_pins import TargetSessionPins

    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_a, _):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "seed pins rollback")

    real_load = TargetSessionPins.load
    boom_once = {"fired": False}

    async def failing_load(session_dir: Path, *, create: bool) -> TargetSessionPins:
        if not create and not boom_once["fired"]:
            boom_once["fired"] = True
            raise RuntimeError("pins load boom")
        return await real_load(session_dir, create=create)

    monkeypatch.setattr(TargetSessionPins, "load", staticmethod(failing_load))

    async with _open_channel(process_services) as (client_b, _):
        with pytest.raises(AppServerResponseError):
            await client_b.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None
    assert sid not in host._store._open

    async with _open_channel(process_services) as (client_c, _):
        await client_c.request(
            "session/resume",
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            ),
        )
        await _run_turn(client_c, sid, "resumed cleanly after pins failure")


@pytest.mark.asyncio
async def test_close_session_skips_unload_while_manager_follower_is_active(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Closing a target session must not unload it while a concurrent LocalSessionManager follower holds residency."""
    from contextlib import AsyncExitStack

    _, sessions_dir, workdir, _ = target_env

    async with AsyncExitStack() as stack:
        channel_stack = AsyncExitStack()
        client, _ = await channel_stack.enter_async_context(
            _open_channel(process_services)
        )
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "keep resident while followed")

        host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
        assert host._store is not None
        manager = host._store._manager

        # Hold a LocalSessionManager follower across the real channel exit -> close_session().
        await stack.enter_async_context(manager.following(sid))
        await channel_stack.aclose()
        assert sid in manager._sessions.records

    # Once no follower remains, unloading clears the resident record.
    await host._store._unload_session(sid)
    assert sid not in manager._sessions.records


@pytest.mark.asyncio
async def test_read_context_fallback_configures_storage_when_target_flag_on(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """_read_context fallback without build_read_context still configures pending storage and legacy sources."""
    from vibe.app_server._unified_harness_backend_adapter import adapt_harness_host

    _, sessions_dir, workdir, _ = target_env
    process = HarnessProcess(
        HarnessFilesManager(sources=("user",)), services=process_services
    )
    adapter = adapt_harness_host(
        None,
        as_runtime_context_builder(process.build_unified_session_context),
        host_factory=process._local_harness_host,
        target_runtimes=process_services.target_runtimes,
        build_read_context=None,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )
    try:
        read_ctx = await adapter._read_context(AgentConfig(cwd=str(workdir)))
        assert read_ctx.storage_root == str(sessions_dir)
        assert adapter._loaded_host is None
        assert adapter._pending_storage_root == str(sessions_dir)
        assert adapter._pending_legacy_sources is not None
    finally:
        await adapter.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_lazy_host_configure_storage_failure_leaves_host_uninitialized(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """If configure_storage raises during lazy _host materialization, _loaded_host stays None and pending sources stay intact."""
    from unittest.mock import MagicMock

    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedReadContext,
        adapt_harness_host,
    )

    created: list[MagicMock] = []
    loader = MagicMock()
    resolver = MagicMock()

    def make_host() -> MagicMock:
        fake = MagicMock()
        created.append(fake)
        if len(created) == 1:
            fake.configure_storage.side_effect = RuntimeError("storage conflict")
        return fake

    adapter = adapt_harness_host(
        None,
        MagicMock(),
        host_factory=make_host,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )
    read_ctx = UnifiedReadContext(
        storage_root=str(tmp_path / "store"),
        config_orchestrator=MagicMock(),
        harness_files=MagicMock(),
        legacy_source_loader=loader,
        legacy_source_resolver=resolver,
        build_agents=MagicMock(),
    )
    adapter._configure_read_host(read_ctx)

    with pytest.raises(SessionBackendError):
        _ = adapter._host
    assert adapter._loaded_host is None
    assert adapter._pending_storage_root == str(tmp_path / "store")
    assert adapter._pending_legacy_sources == (loader, resolver)

    host = adapter._host
    assert adapter._loaded_host is host
    created[-1].configure_legacy_source_loader.assert_called_once_with(loader)
    created[-1].configure_legacy_source_resolver.assert_called_once_with(resolver)


@pytest.mark.asyncio
async def test_close_while_followed_keeps_credentials_and_budget_until_unload(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """When close_session skips unload because a follower/turn is active, credentials and budget stay until unload."""
    from contextlib import AsyncExitStack

    _, sessions_dir, workdir, _ = target_env

    async with AsyncExitStack() as follower_stack:
        channel_stack = AsyncExitStack()
        client, _ = await channel_stack.enter_async_context(
            _open_channel(
                process_services, credentials={"MISTRAL_API_KEY": "secret-inflight"}
            )
        )
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workdir), max_session_tokens=500)
                ),
            )
        )
        sid = started.state.session.id
        await _run_turn(client, sid, "seed inflight")

        host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
        assert host._store is not None
        manager = host._store._manager

        await follower_stack.enter_async_context(manager.following(sid))
        await channel_stack.aclose()

        assert sid not in host._store._open
        assert sid in manager._sessions.records
        runtime_state = host._store._runtime.get(sid)
        assert runtime_state is not None
        assert runtime_state.credentials is not None
        assert runtime_state.budget is not None

    await host._store._unload_session(sid)
    assert sid not in manager._sessions.records
    assert sid not in host._store._runtime


@pytest.mark.asyncio
async def test_failed_post_reopen_setup_releases_target_session_owner(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after host.reopen must roll back target ownership so other channels can resume."""
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_a, _):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "seed post-reopen rollback")

    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )

    async with _open_channel(process_services) as (client_b, _):

        async def fail_prepare(
            _self: object, _backend: object, restore_coro: Any, **_kwargs: object
        ) -> None:
            restore_coro.close()
            raise RuntimeError("prepare boom")

        with monkeypatch.context() as mp:
            mp.setattr(
                UnifiedHarnessBackendHostAdapter,
                "_prepare_opened_backend",
                fail_prepare,
            )
            with pytest.raises(AppServerResponseError):
                await client_b.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                    ),
                )

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None
    assert sid not in host._store._open
    assert sid not in host._store._manager._sessions.records

    async with _open_channel(process_services) as (client_c, _):
        await client_c.request(
            "session/resume",
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            ),
        )
        await _run_turn(client_c, sid, "resumed cleanly by C")


@pytest.mark.asyncio
async def test_same_host_reopen_shuts_down_previous_target_session_and_unloads_on_close(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Direct repeated resume on the same host adapter shuts down the previous target session and unloads on close."""
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_seed, _):
        started = SessionStartResponse.model_validate(
            await client_seed.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_seed, sid, "seed direct reopen")

    from vibe.app_server._unified_harness_backend_adapter import adapt_harness_host

    process = HarnessProcess(
        HarnessFilesManager(sources=("user",)), services=process_services
    )
    adapter = adapt_harness_host(
        None,
        as_runtime_context_builder(process.build_unified_session_context),
        host_factory=process._local_harness_host,
        target_runtimes=process_services.target_runtimes,
        build_read_context=process.build_unified_read_context,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )
    try:
        first = await adapter.resume(
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            )
        )
        second = await adapter.resume(
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            )
        )
        assert first.backend is not second.backend
        assert first.backend._closed is True  # type: ignore[attr-defined]
    finally:
        await adapter.shutdown()
        await process.close()

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None
    assert sid not in host._store._open
    assert sid not in host._store._manager._sessions.records


@pytest.mark.asyncio
async def test_failed_seat_terminal_after_prepare_shuts_down_adapter_and_unloads(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure in seat_terminal (after _prepare_opened_backend starts followers) shuts down the adapter and unloads."""
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_a, _):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "seed seat_terminal rollback")

    async with _open_channel(process_services) as (client_b, _):

        async def fail_seat(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("seat_terminal boom")

        with monkeypatch.context() as mp:
            mp.setattr(UnifiedHarnessBackendAdapter, "seat_terminal", fail_seat)
            with pytest.raises(AppServerResponseError):
                await client_b.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                    ),
                )

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None
    assert sid not in host._store._open
    assert sid not in host._store._manager._sessions.records


@pytest.mark.asyncio
async def test_failed_resume_on_unowned_resident_session_restores_prior_credentials_and_budget(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Channel B fails to resume an unowned-but-resident target session, Channel A's credentials and budget stay intact."""
    from contextlib import AsyncExitStack

    _, sessions_dir, workdir, _ = target_env

    async with AsyncExitStack() as follower_stack:
        channel_a = AsyncExitStack()
        client_a, _ = await channel_a.enter_async_context(
            _open_channel(process_services, credentials={"MISTRAL_API_KEY": "secret-A"})
        )
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workdir), max_session_tokens=500)
                ),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "seed unowned resident")

        host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
        assert host._store is not None
        prior_runtime = host._store._runtime[sid]

        await follower_stack.enter_async_context(host._store._manager.following(sid))
        await channel_a.aclose()
        assert sid not in host._store._open

        async with _open_channel(
            process_services, credentials={"MISTRAL_API_KEY": "secret-B"}
        ) as (client_b, _):

            async def fail_learn(*_args: object, **_kwargs: object) -> None:
                raise RuntimeError("learn_left_turn boom")

            with monkeypatch.context() as mp:
                mp.setattr(host._store, "_learn_left_turn", fail_learn)
                with pytest.raises(AppServerResponseError):
                    await client_b.request(
                        "session/resume",
                        SessionResumeParams(
                            session_id=sid,
                            agent_config=AgentConfig(
                                cwd=str(workdir), max_session_tokens=999
                            ),
                        ),
                    )

        assert sid not in host._store._open
        assert host._store._runtime.get(sid) is prior_runtime

    await host._store._unload_session(sid)
    assert sid not in host._store._runtime


@pytest.mark.asyncio
async def test_cancelled_post_reopen_setup_still_releases_target_session_owner(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a target resume after reopen still shuts down the adapter and releases target ownership."""
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        adapt_harness_host,
    )

    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_seed, _):
        started = SessionStartResponse.model_validate(
            await client_seed.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_seed, sid, "seed cancellation rollback")

    process = HarnessProcess(
        HarnessFilesManager(sources=("user",)), services=process_services
    )
    adapter = adapt_harness_host(
        None,
        as_runtime_context_builder(process.build_unified_session_context),
        host_factory=process._local_harness_host,
        target_runtimes=process_services.target_runtimes,
        build_read_context=process.build_unified_read_context,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )
    try:

        async def cancel_in_seat(*_args: object, **_kwargs: object) -> None:
            raise asyncio.CancelledError

        async def cancel_in_shutdown(*_args: object, **_kwargs: object) -> None:
            raise asyncio.CancelledError

        with monkeypatch.context() as mp:
            mp.setattr(UnifiedHarnessBackendAdapter, "seat_terminal", cancel_in_seat)
            mp.setattr(UnifiedHarnessBackendAdapter, "shutdown", cancel_in_shutdown)
            with pytest.raises(asyncio.CancelledError):
                await adapter.resume(
                    SessionResumeParams(
                        session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                    )
                )
    finally:
        await adapter.shutdown()
        await process.close()

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None
    assert sid not in host._store._open

    async with _open_channel(process_services) as (client_c, _):
        await client_c.request(
            "session/resume",
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            ),
        )
        await _run_turn(client_c, sid, "resumed cleanly after cancellation")


@pytest.mark.asyncio
async def test_failing_superseded_target_shutdown_does_not_fail_reopen(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception shutting down a superseded target adapter must not fail the successful reopen or leak ownership."""
    from vibe.app_server._unified_harness_backend_adapter import adapt_harness_host

    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_seed, _):
        started = SessionStartResponse.model_validate(
            await client_seed.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_seed, sid, "seed superseded shutdown error")

    process = HarnessProcess(
        HarnessFilesManager(sources=("user",)), services=process_services
    )
    adapter = adapt_harness_host(
        None,
        as_runtime_context_builder(process.build_unified_session_context),
        host_factory=process._local_harness_host,
        target_runtimes=process_services.target_runtimes,
        build_read_context=process.build_unified_read_context,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )
    try:
        first = await adapter.resume(
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            )
        )

        async def broken_shutdown(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("superseded shutdown boom")

        monkeypatch.setattr(first.backend, "shutdown", broken_shutdown)
        second = await adapter.resume(
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            )
        )
        assert second.backend is not first.backend
    finally:
        await adapter.shutdown()
        await process.close()

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None
    assert sid not in host._store._open
    assert sid not in host._store._manager._sessions.records


@pytest.mark.asyncio
async def test_relocating_open_and_closed_target_sessions_creates_zero_local_hosts(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving an open or closed target session never creates a local Host and move_closed unloads the session."""
    from vibe.app_server.protocol import SessionRelocateParams

    _, sessions_dir, workdir, _ = target_env
    dir_b = tmp_path / "dest_b"
    dir_c = tmp_path / "dest_c"
    dir_b.mkdir()
    dir_c.mkdir()

    local_host_creations = 0
    real_create = _runtime.create_experimental_harness_host

    def counting_create(*args: Any, **kwargs: Any) -> Any:
        nonlocal local_host_creations
        local_host_creations += 1
        return real_create(*args, **kwargs)

    monkeypatch.setattr(_runtime, "create_experimental_harness_host", counting_create)

    async with _open_channel(process_services) as (client_a, _):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "before move")
        await client_a.request(
            "session/relocate", SessionRelocateParams(session_id=sid, cwd=str(dir_b))
        )
        assert local_host_creations == 0

    async with _open_channel(process_services) as (client_b, _):
        await client_b.request(
            "session/relocate", SessionRelocateParams(session_id=sid, cwd=str(dir_c))
        )
        assert local_host_creations == 0

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None
    assert sid not in host._store._open
    assert sid not in host._store._manager._sessions.records


@pytest.mark.asyncio
async def test_close_session_unloads_even_when_transport_close_fails(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transport close error during close_session must still unload the residency and release FileSessionLock."""
    from vibe.app_server._target_runtime_session import TargetRuntimeSession
    from vibe.app_server._unified_harness_backend_adapter import adapt_harness_host

    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_a, _):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "turn before failing close")

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None

    process = HarnessProcess(
        HarnessFilesManager(sources=("user",)), services=process_services
    )
    adapter = adapt_harness_host(
        None,
        as_runtime_context_builder(process.build_unified_session_context),
        host_factory=process._local_harness_host,
        target_runtimes=process_services.target_runtimes,
        build_read_context=process.build_unified_read_context,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )
    try:
        resumed = await adapter.resume(
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            )
        )
        session = getattr(resumed.backend, "_session", None)
        assert isinstance(session, TargetRuntimeSession)
        assert sid in host._store._manager._sessions.records

        real_close = session._transport.close

        async def failing_close() -> None:
            await real_close()
            raise RuntimeError("transport close failed")

        with monkeypatch.context() as mp:
            mp.setattr(session._transport, "close", failing_close)
            with pytest.raises(RuntimeError, match="transport close failed"):
                await host.close_session(session)

        assert sid not in host._store._manager._sessions.records
    finally:
        await adapter.shutdown()
        await process.close()

    other_services = ProcessServices.create()
    try:
        async with _open_channel(other_services) as (client_other, _):
            reopened = await client_other.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )
            assert reopened["state"]["session"]["id"] == sid
    finally:
        await other_services.close()


@pytest.mark.asyncio
async def test_credential_mode_change_while_followed_refuses_open_instead_of_stale_binding(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """If an active follower blocks unloading during a credential-mode switch, resume must fail with CONFLICT instead of running on stale credentials."""
    _, sessions_dir, workdir, server = target_env

    async with _open_channel(
        process_services, credentials={"MISTRAL_API_KEY": "secret-A"}
    ) as (client_a, _):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "seed")

    provider_file = sessions_dir / "unified" / sid / "target" / "provider"
    saved_provider = provider_file.read_text(encoding="utf-8")
    provider_file.unlink()

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None

    async with _open_channel(process_services) as (client_static, _):
        await client_static.request(
            "session/resume",
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            ),
        )
        await _run_turn(client_static, sid, "static turn")
        async with host._store._manager.following(sid):
            await client_static.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
            provider_file.write_text(saved_provider, encoding="utf-8")

            async with _open_channel(
                process_services, credentials={"MISTRAL_API_KEY": "secret-B"}
            ) as (client_b, _):
                with pytest.raises(AppServerResponseError) as exc_info:
                    await client_b.request(
                        "session/resume",
                        SessionResumeParams(
                            session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                        ),
                    )
                assert exc_info.value.error.code == ProtocolErrorCode.CONFLICT

    seen_before = len(server.requests)
    async with _open_channel(
        process_services, credentials={"MISTRAL_API_KEY": "secret-B"}
    ) as (client_c, _):
        await client_c.request(
            "session/resume",
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            ),
        )
        await _run_turn(client_c, sid, "turn with secret-B")
    new_requests = server.requests[seen_before:]
    assert new_requests
    assert all(
        req.headers.get("authorization") == "Bearer secret-B" for req in new_requests
    )


@pytest.mark.asyncio
async def test_deferred_unload_releases_lock_automatically_when_external_follower_exits(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """When an external follower defers close_session unload, exiting the follower unloads automatically."""
    from contextlib import AsyncExitStack

    _, sessions_dir, workdir, _ = target_env

    async with AsyncExitStack() as follower_stack:
        channel_stack = AsyncExitStack()
        client_a, _ = await channel_stack.enter_async_context(
            _open_channel(process_services)
        )
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "turn before deferred unload")

        host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
        assert host._store is not None
        manager = host._store._manager

        await follower_stack.enter_async_context(manager.following(sid))
        await channel_stack.aclose()

        assert sid in manager._sessions.records

    # Exiting follower_stack releases the follower; deferred unload must evict
    # without manual unload, then release Vibe's lease.
    async with asyncio.timeout(2.0):
        while sid in manager._sessions.records or sid in held_session_ids(sessions_dir):
            await asyncio.sleep(0.01)

    assert sid not in host._store._runtime

    other_services = ProcessServices.create()
    try:
        async with _open_channel(other_services) as (client_other, _):
            reopened = await client_other.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )
            assert reopened["state"]["session"]["id"] == sid
    finally:
        await other_services.close()


@pytest.mark.asyncio
async def test_close_session_waits_for_slow_transport_stream_release_without_100ms_drop(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Even if a transport's own read_events task takes >150 ms to unwind, close_session waits and unloads."""
    from mistralai_vibe_local_harness.session_api.app_server.session.procedures.session import (
        SessionReadParams as ApiSessionReadParams,
    )
    from vibe.app_server._session_api_commands import EventsReadParams
    from vibe.app_server._target_runtime_session import TargetRuntimeSession
    from vibe.app_server._unified_harness_backend_adapter import adapt_harness_host

    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_a, _):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "seed slow stream")

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    store = host._store
    assert store is not None

    process = HarnessProcess(
        HarnessFilesManager(sources=("user",)), services=process_services
    )
    adapter = adapt_harness_host(
        None,
        as_runtime_context_builder(process.build_unified_session_context),
        host_factory=process._local_harness_host,
        target_runtimes=process_services.target_runtimes,
        build_read_context=process.build_unified_read_context,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
        http_pool=process_services.http_pool,
    )
    try:
        resumed = await adapter.resume(
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            )
        )
        session = getattr(resumed.backend, "_session", None)
        assert isinstance(session, TargetRuntimeSession)
        transport = session._transport
        read = await transport.read_with_extensions(
            ApiSessionReadParams(session_id=sid)
        )
        residency = store._manager._sessions.find_residency(sid)
        assert residency is not None

        real_read_events = transport._attachment.read_events

        async def slow_read_events(params: Any) -> Any:
            async with store._manager.following(sid):
                async for item in real_read_events(params):
                    yield item
                # Simulate >100 ms scheduling delay before the transport's follower exits.
                await asyncio.sleep(0.2)

        transport._attachment.read_events = slow_read_events  # type: ignore[method-assign]

        async def consume_stream() -> None:
            stream = transport.read_events(
                EventsReadParams(session_id=sid, after_event_id=read[0].last_event_id)
            )
            async for _ in stream:
                pass

        stream_task = asyncio.create_task(consume_stream())
        async with asyncio.timeout(2.0):
            while not residency.followers:
                await asyncio.sleep(0.01)

        await host.close_session(session)
        await stream_task

        assert sid not in store._manager._sessions.records
    finally:
        await adapter.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_write_title_on_closed_session_unloads_and_releases_lock(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """Writing a generated title to a closed target session must unload afterward so FileSessionLock is not leaked."""
    _, sessions_dir, workdir, _ = target_env

    async with _open_channel(process_services) as (client_a, _):
        started = SessionStartResponse.model_validate(
            await client_a.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_a, sid, "seed title write")
        await client_a.request("session/stop", SessionStopParams(session_id=sid))

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None
    assert sid not in host._store._manager._sessions.records

    await host.write_title(sid, "Generated title after close")
    assert sid not in host._store._manager._sessions.records

    other_services = ProcessServices.create()
    try:
        async with _open_channel(other_services) as (client_other, _):
            reopened = await client_other.request(
                "session/resume",
                SessionResumeParams(
                    session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
                ),
            )
            assert reopened["state"]["session"]["id"] == sid
            assert (
                reopened["state"]["session"]["title"] == "Generated title after close"
            )
    finally:
        await other_services.close()


@pytest.mark.asyncio
async def test_failed_post_open_same_owner_reopen_restores_live_session_bindings(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-owner reopen failing after _open_locked (in seat_terminal) restores the live session's open/runtime/genai bindings."""
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        adapt_harness_host,
    )

    _, sessions_dir, workdir, _ = target_env
    other_dir = workdir.parent / "reopen-other-dir"
    other_dir.mkdir()

    async with _open_channel(process_services) as (client_seed, _):
        started = SessionStartResponse.model_validate(
            await client_seed.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_seed, sid, "seed post-open same-owner rollback")

    process = HarnessProcess(
        HarnessFilesManager(sources=("user",)), services=process_services
    )
    adapter = adapt_harness_host(
        None,
        as_runtime_context_builder(process.build_unified_session_context),
        host_factory=process._local_harness_host,
        target_runtimes=process_services.target_runtimes,
        build_read_context=process.build_unified_read_context,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
        session_hosts=process_services.session_hosts,
    )
    try:
        first = await adapter.resume(
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            )
        )
        host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
        assert host._store is not None
        store = host._store
        prior_open = store._open[sid]
        prior_runtime = store._runtime[sid]

        async def fail_seat(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("seat_terminal boom on same-owner reopen")

        with monkeypatch.context() as mp:
            mp.setattr(UnifiedHarnessBackendAdapter, "seat_terminal", fail_seat)
            with pytest.raises(RuntimeError, match="seat_terminal boom"):
                await adapter.resume(
                    SessionResumeParams(
                        session_id=sid, agent_config=AgentConfig(cwd=str(other_dir))
                    )
                )

        assert adapter._adapters[sid] is first.backend
        assert store._open[sid] is prior_open
        assert store._runtime[sid] is prior_runtime
    finally:
        await adapter.shutdown()
        await process.close()

    assert sid not in store._open
    assert sid not in store._manager._sessions.records


@pytest.mark.asyncio
async def test_cold_target_resume_avoids_duplicate_snapshot_pins_and_session_read_rpc(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold-reopening a target session reuses the snapshot summary and pins cache
    and learns left-turn state from the record yielded by ``following()`` without
    a second ``app_server/session/read`` RPC.
    """
    from mistralai.vibe.harness.app_server.session.local import LocalManagerAttachment

    from vibe.app_server import _target_session_store

    _home, sessions_dir, workdir, _server = target_env
    async with _open_channel(process_services) as (client_seed, _):
        started = SessionStartResponse.model_validate(
            await client_seed.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workdir), auto_approve=True)
                ),
            )
        )
        sid = started.state.session.id
        await _run_turn(client_seed, sid, "seed cold resume efficiency")

    host = process_services.target_runtimes.for_storage_root(str(sessions_dir))
    assert host._store is not None
    assert sid not in host._store._manager._sessions.records
    from vibe.app_server._target_session_pins import evict_target_pins_cache

    evict_target_pins_cache(sessions_dir / "unified" / sid)

    snapshot_loads = 0
    real_load_snapshot = _target_session_store.load_reopen_snapshot

    async def counted_load_snapshot(journal: Path, session_id: str) -> Any:
        nonlocal snapshot_loads
        if session_id == sid:
            snapshot_loads += 1
        return await real_load_snapshot(journal, session_id)

    pins_reads = 0
    pins_path = sessions_dir / "unified" / sid / "target" / "pins.json"
    real_read_text = Path.read_text

    def counted_read_text(self: Path, *args: object, **kwargs: object) -> str:
        nonlocal pins_reads
        if self == pins_path:
            pins_reads += 1
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    open_read_rpcs = 0
    real_request = LocalManagerAttachment.request
    in_open = False
    real_open_locked = host._store._open_locked

    async def tracked_open_locked(*args: Any, **kwargs: Any) -> Any:
        nonlocal in_open
        in_open = True
        try:
            return await real_open_locked(*args, **kwargs)
        finally:
            in_open = False

    async def counted_request(
        self: LocalManagerAttachment, method: str, *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal open_read_rpcs
        if in_open and method == "app_server/session/read":
            open_read_rpcs += 1
        return await real_request(self, method, *args, **kwargs)

    monkeypatch.setattr(
        _target_session_store, "load_reopen_snapshot", counted_load_snapshot
    )
    monkeypatch.setattr(Path, "read_text", counted_read_text)
    monkeypatch.setattr(host._store, "_open_locked", tracked_open_locked)
    monkeypatch.setattr(LocalManagerAttachment, "request", counted_request)

    async with _open_channel(process_services) as (client_resume, _):
        await client_resume.request(
            "session/resume",
            SessionResumeParams(
                session_id=sid, agent_config=AgentConfig(cwd=str(workdir))
            ),
        )

    assert snapshot_loads == 1
    assert pins_reads == 1
    assert open_read_rpcs == 0


@pytest.mark.asyncio
async def test_a_target_session_summarizes_from_a_message_and_goes_on_from_the_summary(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target Session that ran two Turns, with a model that answers "answer" to a Turn
        and "the summary" to the summarizer.
    *Do*: Summarize from its second question, then run a third Turn.
    *Assert*: The summary is made and answered (not refused as a conversation that changed while
        it ran), the Session's history keeps the first question and a summary checkpoint in
        place of the second question, and the third Turn's request carries the first question,
        the summary and the third question but no longer the second question.
    """
    _, _, workdir, server = target_env
    server.responder = lambda request: (
        (
            "the summary"
            if "summarizer" in json.dumps(request.body["messages"][0])
            else "answer"
        ),
        20,
        10,
    )

    async def history(client: AppServerClient, session_id: str) -> list[Any]:
        read = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        )
        assert read.state.history is not None
        return list(read.state.history)

    def user_texts(entries: list[Any]) -> list[str]:
        return [
            getattr(block, "text", "")
            for entry in entries
            if entry.type == "message" and entry.role == "user"
            for block in entry.content
        ]

    async with _open_channel(process_services) as (client, _proc):
        start = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
            )
        )
        session_id = start.state.session.id
        await _run_turn(client, session_id, "first question")
        await _run_turn(client, session_id, "second question")
        before = await history(client, session_id)
        second = next(
            entry
            for entry in before
            if entry.type == "message"
            and entry.role == "user"
            and "second question" in user_texts([entry])
        )

        # Do
        summary = SessionRewindSummarizeResponse.model_validate(
            await client.request(
                "session/rewind/summarize",
                SessionRewindSummarizeParams(
                    session_id=session_id, entry_id=second.id, scope="from_here"
                ),
            )
        )
        after = await history(client, session_id)
        server.requests.clear()
        await _run_turn(client, session_id, "third question")

    # Assert
    assert summary.summary == "the summary"
    assert "second question" in user_texts(before)
    assert "first question" in user_texts(after)
    assert "second question" not in user_texts(after)
    assert any(entry.type == "checkpoint" for entry in after)
    sent = json.dumps([
        request.body["messages"]
        for request in server.requests
        if request.path.endswith("/chat/completions")
    ])
    assert "first question" in sent
    assert "third question" in sent
    assert "second question" not in sent
    assert "the summary" in sent


@pytest.mark.asyncio
async def test_shared_target_store_isolates_catalogue_credentials_pool_and_provider_switch(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from mistralai.vibe.harness.runtime.completion.profile import (
        PROCESS_CATALOGUE_CACHE,
    )

    vibe_home, sessions_dir, workdir, server = target_env
    server.keep_alive = True
    port = server.port
    _write_config(
        vibe_home,
        sessions_dir,
        port=port,
        active_model="gateway-alias",
        providers_toml=(
            f'[[providers]]\nname = "gateway"\napi_base = "http://127.0.0.1:{port}/v1"\n'
            'api_key_env_var = "GATEWAY_API_KEY"\napi_style = "openai"\n\n'
            f'[[providers]]\nname = "mistral"\napi_base = "http://127.0.0.1:{port}/v1"\n'
            'api_key_env_var = "MISTRAL_API_KEY"\nbackend = "mistral"\n'
            'extra_headers = { "x-provider-tag" = "mistral-provider" }\n\n'
            f'[[providers]]\nname = "anthropic"\napi_base = "http://127.0.0.1:{port}"\n'
            'api_key_env_var = "ANTHROPIC_API_KEY"\napi_style = "anthropic"\n\n'
            '[[models]]\nname = "gateway-model"\nprovider = "gateway"\nalias = "gateway-alias"\n\n'
            '[[models]]\nname = "mistral-cat"\nprovider = "mistral"\nalias = "mistral-alias"\n\n'
            '[[models]]\nname = "claude-cat"\nprovider = "anthropic"\nalias = "anthropic-alias"\n'
        ),
    )
    monkeypatch.setenv("GATEWAY_API_KEY", "server-gw")
    monkeypatch.setenv("MISTRAL_API_KEY", "server-mistral")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "server-anthropic")
    PROCESS_CATALOGUE_CACHE.clear()
    creds_a = {
        "GATEWAY_API_KEY": "gw-a",
        "MISTRAL_API_KEY": "mistral-a",
        "ANTHROPIC_API_KEY": "anthropic-a",
    }
    creds_b = {"MISTRAL_API_KEY": "mistral-b", "ANTHROPIC_API_KEY": "anthropic-b"}
    try:
        async with (
            _open_channel(process_services, credentials=creds_a) as (client_a, _),
            _open_channel(process_services, credentials=creds_b) as (client_b, _),
        ):

            async def _start(client: AppServerClient, model: str | None = None) -> str:
                params = SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workdir)),
                    model=model,
                    session_only=model is not None,
                )
                sid = SessionStartResponse.model_validate(
                    await client.request("session/start", params)
                ).state.session.id
                await _run_turn(client, sid, "ping")
                return sid

            sid = await _start(client_a)
            assert not [r for r in server.requests if r.path.startswith("/v1/models/")]
            for alias in ("mistral-alias", "anthropic-alias"):
                params = ModelConfigWriteParams(
                    session_id=sid, model_alias=alias, session_only=True
                )
                res = await client_a.request("config/model/write", params)
                assert (
                    ConfigWriteResponse.model_validate(res).status
                    == RuntimeMutationStatus.APPLIED
                )
            for client, alias in (
                (client_b, "mistral-alias"),
                (client_b, "anthropic-alias"),
                (client_a, "mistral-alias"),
                (client_b, "anthropic-alias"),
            ):
                await _start(client, alias)
    finally:
        PROCESS_CATALOGUE_CACHE.clear()

    cat_reqs = [r for r in server.requests if r.path.startswith("/v1/models/")]
    assert [
        (
            r.path,
            r.headers.get("authorization"),
            r.headers.get("x-provider-tag"),
            r.headers.get("x-api-key"),
        )
        for r in cat_reqs
    ] == [
        ("/v1/models/mistral-cat", "Bearer mistral-a", "mistral-provider", None),
        ("/v1/models/claude-cat", None, None, "anthropic-a"),
        ("/v1/models/mistral-cat", "Bearer mistral-b", "mistral-provider", None),
        ("/v1/models/claude-cat", None, None, "anthropic-b"),
    ]
    assert len({r.conn_id for r in cat_reqs}) < len(cat_reqs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_style", "completion_path"),
    [
        ("openai", "/v1/chat/completions"),
        ("openai-responses", "/v1/responses"),
        ("anthropic", "/v1/messages"),
    ],
)
@pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "keyless"])
async def test_non_mistral_target_provider_forwards_headers_keyless_and_reloads(
    target_env: tuple[Path, Path, Path, _FakeOpenAIServer],
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    api_style: str,
    completion_path: str,
    keyed: bool,
) -> None:
    from mistralai.vibe.harness.runtime.completion.profile import (
        PROCESS_CATALOGUE_CACHE,
    )

    vibe_home, sessions_dir, workdir, server = target_env
    is_anthropic = api_style == "anthropic"
    model_name = "claude-custom" if is_anthropic else "gpt-custom"
    base_suffix = "" if is_anthropic else "/v1"

    def _write(static_value: str) -> None:
        _write_config(
            vibe_home,
            sessions_dir,
            port=server.port,
            active_model="gateway-alias",
            providers_toml=(
                "[[providers]]\n"
                'name = "gateway"\n'
                f'api_base = "http://127.0.0.1:{server.port}{base_suffix}"\n'
                f'api_key_env_var = "{"PROV_API_KEY" if keyed else ""}"\n'
                f'api_style = "{api_style}"\n'
                f'extra_headers = {{ "X-Static" = "{static_value}", '
                '"X-Project-Id" = "static-fallback", '
                '"X-Invalid" = "keep-invalid" }\n'
                'env_http_headers = { "x-project-id" = "CLIENT_PROJECT_ID", '
                '"x-unset" = "UNSET_HEADER_VAR", '
                '"x-invalid" = "BAD_HEADER_VAR" }\n\n'
                "[[models]]\n"
                f'name = "{model_name}"\n'
                'provider = "gateway"\n'
                'alias = "gateway-alias"\n'
            ),
        )

    _write("initial")
    monkeypatch.setenv("PROV_API_KEY", "ambient-key")
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-anthropic")
    monkeypatch.setenv("CLIENT_PROJECT_ID", "env-project")
    monkeypatch.setenv("BAD_HEADER_VAR", "bad\r\nvalue")
    monkeypatch.delenv("UNSET_HEADER_VAR", raising=False)
    PROCESS_CATALOGUE_CACHE.clear()
    try:
        creds = {"PROV_API_KEY": "client-key"} if keyed else None
        async with _open_channel(process_services, credentials=creds) as (client, _):
            sid = SessionStartResponse.model_validate(
                await client.request(
                    "session/start",
                    SessionStartParams(agent_config=AgentConfig(cwd=str(workdir))),
                )
            ).state.session.id
            await _run_turn(client, sid, "hi")
            _write("reloaded")
            await client.request("config/reload", ConfigReloadParams(session_id=sid))
            await _run_turn(client, sid, "again")
    finally:
        PROCESS_CATALOGUE_CACHE.clear()

    assert (sessions_dir / "unified" / sid / TARGET_JOURNAL).exists()
    completions = [r for r in server.requests if r.path == completion_path]
    assert len(completions) == 2
    cat_reqs = [r for r in server.requests if r.path == f"/v1/models/{model_name}"]
    assert len(cat_reqs) == (1 if is_anthropic else 0)
    auth_header, auth_prefix = (
        ("x-api-key", "") if is_anthropic else ("authorization", "Bearer ")
    )
    for req in (*completions, *cat_reqs):
        if keyed:
            assert req.headers.get(auth_header) == f"{auth_prefix}client-key"
        else:
            assert "authorization" not in req.headers
            assert "x-api-key" not in req.headers
        assert req.header_values.get("x-project-id") == ["env-project"]
        assert req.headers.get("x-invalid") == "keep-invalid"
        assert "x-unset" not in req.headers
    assert [r.headers.get("x-static") for r in (*cat_reqs, *completions)] == [
        *(["initial"] if cat_reqs else []),
        "initial",
        "reloaded",
    ]
