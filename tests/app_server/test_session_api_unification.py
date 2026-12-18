from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import gc
import json
from pathlib import Path
import sys
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustLLMCallAction,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from tests.app_server._session_api_harness import use_answering_model
from tests.stubs.app_server import FakeSessionBackendServices
from tests.stubs.local_sandbox import ScriptedModel
from tests.stubs.subagent_programs import spawn_only
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server._session_api_projection import ApiHistoryProjection
from vibe.app_server._session_api_session import ApiSessionState
from vibe.app_server._session_api_streams import SessionApiStreams
from vibe.app_server._session_follower import (
    EndedTurn,
    FollowedSessionState,
    SessionFollowerConsumer,
)
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
    UnifiedSessionContext,
)
from vibe.app_server.models import (
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicSessionState,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    PageRequest,
    SessionOptions,
    SessionReadParams,
    SessionRewindParams,
    SessionStartParams,
    TurnStartParams,
)
from vibe.core.agents.manager import AgentManager
from vibe.core.tools.manager import ToolManager

pytestmark = pytest.mark.timeout(30)

_TIMEOUT_S = 10
_USAGE = RustTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)


class _Recorder(SessionFollowerConsumer):
    def __init__(self) -> None:
        self.entries: list[PublicHistoryEntry] = []
        self.turn_ends: list[EndedTurn] = []
        self.resets = 0
        self.states: list[FollowedSessionState] = []
        self._changed = asyncio.Event()

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        self.entries.append(entry)
        self._changed.set()

    def turn_ended(self, ended: EndedTurn) -> None:
        self.turn_ends.append(ended)
        self._changed.set()

    def history_reset(self) -> None:
        self.resets += 1
        self._changed.set()

    def state_updated(self, state: FollowedSessionState) -> None:
        self.states.append(state)
        self._changed.set()

    async def wait_for(self, predicate: Callable[[], bool]) -> None:
        async def poll() -> None:
            while not predicate():
                self._changed.clear()
                if predicate():
                    return
                await self._changed.wait()

        await asyncio.wait_for(poll(), timeout=_TIMEOUT_S)

    def completed_assistant_texts(self) -> list[str]:
        return [
            entry.text
            for entry in self.entries
            if isinstance(entry, PublicMessageEntry)
            and entry.role == "assistant"
            and entry.generation_status is PublicEntryGenerationStatus.COMPLETED
        ]


def _live_ids(*types: type[object]) -> dict[type[object], set[int]]:
    gc.collect()
    objects = gc.get_objects()
    ids: dict[type[object], set[int]] = {t: set() for t in types}
    for obj in objects:
        obj_type = type(obj)
        if obj_type in ids:
            ids[obj_type].add(id(obj))
    del objects
    return ids


def _count_new(
    before: dict[type[object], set[int]], *types: type[object]
) -> dict[type[object], int]:
    after = _live_ids(*types)
    return {t: len(after[t] - before[t]) for t in types}


async def _start_turn(backend: UnifiedHarnessBackendAdapter, text: str) -> None:
    result = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text=text)]
        )
    )
    if result.after_response is not None:
        result.after_response()


def _sse_answer(text: str) -> httpx.Response:
    import json

    chunk_text = json.dumps({
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "mistral-vibe-cli-latest",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": text},
                "finish_reason": None,
            }
        ],
    })
    chunk_done = json.dumps({
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "mistral-vibe-cli-latest",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })
    body = f"data: {chunk_text}\n\ndata: {chunk_done}\n\ndata: [DONE]\n\n"
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode("utf-8")
    )


@pytest.mark.asyncio
async def test_subscribed_session_keeps_one_api_state_projection_and_stream_and_follows_across_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Opening and subscribing to a local Session API session keeps a single
    ApiSessionState, ApiHistoryProjection, and SessionApiStreams, while
    SessionFollower delivers turns while subscribed, after disconnect, and
    after resubscribing.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    answers = iter(["first-answer", "unsubscribed-answer", "resubscribed-answer"])

    async def answer(action: Any, *_args: Any, **_kwargs: Any) -> Any:
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[RustTextContentBlock(text=next(answers))],
                finish_reason="stop",
                usage=_USAGE,
            ),
        )

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    before = _live_ids(ApiSessionState, ApiHistoryProjection, SessionApiStreams)
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        sub1 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain1 = asyncio.create_task(_drain(sub1.events))
        try:
            await _start_turn(backend, "turn 1")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)

            counts_sub1 = _count_new(
                before, ApiSessionState, ApiHistoryProjection, SessionApiStreams
            )
            assert counts_sub1[ApiSessionState] == 1
            assert counts_sub1[ApiHistoryProjection] == 1
            assert counts_sub1[SessionApiStreams] == 1
        finally:
            drain1.cancel()
            with suppress(asyncio.CancelledError):
                await drain1
            await asyncio.sleep(0.05)

        await _start_turn(backend, "turn 2")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
        counts_unsub = _count_new(before, ApiSessionState, ApiHistoryProjection)
        assert counts_unsub[ApiSessionState] == 1
        assert counts_unsub[ApiHistoryProjection] == 1

        sub2 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain2 = asyncio.create_task(_drain(sub2.events))
        try:
            await _start_turn(backend, "turn 3")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 3)

            counts_sub2 = _count_new(
                before, ApiSessionState, ApiHistoryProjection, SessionApiStreams
            )
            assert counts_sub2[ApiSessionState] == 1
            assert counts_sub2[ApiHistoryProjection] == 1
            assert counts_sub2[SessionApiStreams] == 1
        finally:
            drain2.cancel()
            with suppress(asyncio.CancelledError):
                await drain2

        assert recorder.completed_assistant_texts() == [
            "first-answer",
            "unsubscribed-answer",
            "resubscribed-answer",
        ]
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_target_runtime_keeps_one_api_state_projection_stream_and_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Opening and subscribing to a target-runtime Session keeps a single
    ApiSessionState, ApiHistoryProjection, SessionApiStreams, and
    UnifiedSessionContext, and SessionFollower tracks turns across disconnect.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    # Target releases use HTTPX or HTTPX2 for model facts and SDK completions.
    with (
        respx.mock(using="httpcore", assert_all_called=False) as httpcore_router,
        respx.mock(using="httpcore2", assert_all_called=False) as httpcore2_router,
    ):
        for router in (httpcore_router, httpcore2_router):
            router.get(url__regex=r"https://api\.mistral\.ai/v1/models.*").mock(
                return_value=httpx.Response(
                    200, json={"id": "model", "max_context_length": 128_000}
                )
            )
            router.post("https://api.mistral.ai/v1/chat/completions").mock(
                side_effect=[_sse_answer("target-sub"), _sse_answer("target-unsub")]
            )
        process = HarnessProcess(services=process_services)
        monkeypatch.setattr(
            process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
        )
        host = cast(
            Any,
            process.create_session_backend_host(
                cast(Any, FakeSessionBackendServices())
            ),
        )
        recorder = _Recorder()
        before = _live_ids(
            ApiSessionState,
            ApiHistoryProjection,
            SessionApiStreams,
            UnifiedSessionContext,
        )
        try:
            started = await host.start(
                SessionStartParams(
                    agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True)
                )
            )
            backend: UnifiedHarnessBackendAdapter = started.backend
            assert backend.runtime_host.runtime_type == "target"
            backend.session_follower.add_consumer(recorder)

            sub = await backend.subscribe(
                SessionReadParams(session_id=backend.session_id)
            )
            drain = asyncio.create_task(_drain(sub.events))
            try:
                await _start_turn(backend, "target turn 1")
                await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)

                counts = _count_new(
                    before,
                    ApiSessionState,
                    ApiHistoryProjection,
                    SessionApiStreams,
                    UnifiedSessionContext,
                )
                assert counts[ApiSessionState] == 1
                assert counts[ApiHistoryProjection] == 1
                assert counts[SessionApiStreams] == 1
                assert counts[UnifiedSessionContext] == 1
            finally:
                drain.cancel()
                with suppress(asyncio.CancelledError):
                    await drain
                await asyncio.sleep(0.05)

            await _start_turn(backend, "target turn 2")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
            assert recorder.completed_assistant_texts() == [
                "target-sub",
                "target-unsub",
            ]
        finally:
            await host.shutdown()
            await process.close()


@pytest.mark.asyncio
async def test_subscribed_session_tool_bridge_runs_tools_on_single_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """App-server tools (vibe.todo) still execute while subscribed (using the
    unified SessionApiStreams) and after client disconnect.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    step = 0

    async def model(action: Any, *_args: Any, **_kwargs: Any) -> Any:
        nonlocal step
        step += 1
        if step in {1, 3}:
            return RustCompletionSucceededEvent(
                action_id=action.action_id,
                result=RustCompletionResult(
                    parts=[
                        RustCompletionResultToolCallPart(
                            id=f"call-{step}",
                            name="todo",
                            arguments_json='{"action": "read"}',
                        )
                    ],
                    finish_reason="tool_call",
                    usage=_USAGE,
                ),
            )
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[RustTextContentBlock(text=f"done-{step}")],
                finish_reason="stop",
                usage=_USAGE,
            ),
        )

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    before = _live_ids(SessionApiStreams)
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        sub = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain = asyncio.create_task(_drain(sub.events))
        try:
            await _start_turn(backend, "check todos while subscribed")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
            counts = _count_new(before, SessionApiStreams)
            assert counts[SessionApiStreams] == 1
        finally:
            drain.cancel()
            with suppress(asyncio.CancelledError):
                await drain
            await asyncio.sleep(0.05)

        await _start_turn(backend, "check todos while unsubscribed")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
        assert recorder.completed_assistant_texts() == ["done-2", "done-4"]
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_session_api_streams_releases_child_reads_after_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Subagent SessionReadResponses are popped from SessionApiStreams._child_reads
    once adopted during dynamic subagent registration and on resubscribe.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    model = ScriptedModel({
        "SPAWN_CHILD": [
            ("run_typescript", {"code": spawn_only("researcher", "CHILD_TASK")})
        ]
    })
    monkeypatch.setattr(_local_actions, "execute_completion", model)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        sub1 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain1 = asyncio.create_task(_drain(sub1.events))
        try:
            await asyncio.sleep(0)
            api_path = backend._api_path
            assert api_path is not None
            streams1 = api_path._streams
            assert streams1 is not None

            await _start_turn(backend, "SPAWN_CHILD")
            deadline = asyncio.get_running_loop().time() + _TIMEOUT_S
            while len(api_path._states) < 2:
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.02)
            assert streams1.child_reads() == {}
            assert streams1._child_reads == {}
        finally:
            drain1.cancel()
            with suppress(asyncio.CancelledError):
                await drain1
            await asyncio.sleep(0.05)

        # Resubscribe while the subagent already exists: subscribe() adopts it
        # and must also release _child_reads immediately.
        sub2 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain2 = asyncio.create_task(_drain(sub2.events))
        try:
            await asyncio.sleep(0)
            api_path = backend._api_path
            assert api_path is not None
            streams2 = api_path._streams
            assert streams2 is not None
            assert len(api_path._states) >= 2
            assert streams2.child_reads() == {}
            assert streams2._child_reads == {}
        finally:
            drain2.cancel()
            with suppress(asyncio.CancelledError):
                await drain2
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_approve", [False, True])
async def test_open_session_retains_single_unified_session_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    auto_approve: bool,
) -> None:
    """Opening a session retains exactly one UnifiedSessionContext, one
    AgentManager, and one ToolManager (both with and without auto_approve).
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    before = _live_ids(UnifiedSessionContext, AgentManager, ToolManager)
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(
                    cwd=str(tmp_path), auto_approve=auto_approve
                )
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        sub = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain = asyncio.create_task(_drain(sub.events))
        try:
            await asyncio.sleep(0.1)
            counts = _count_new(
                before, UnifiedSessionContext, AgentManager, ToolManager
            )
            assert counts[UnifiedSessionContext] == 1
            assert counts[AgentManager] == 1
            assert counts[ToolManager] == 1
        finally:
            drain.cancel()
            with suppress(asyncio.CancelledError):
                await drain
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_mcp_session_retains_single_context_agent_and_tool_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Opening a session with a configured stdio MCP server and auto_approve=True
    retains only one UnifiedSessionContext, AgentManager, and ToolManager.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    mcp_script = tmp_path / "echo_mcp.py"
    mcp_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    mid = msg.get('id')\n"
        "    m = msg.get('method')\n"
        "    if mid is None: continue\n"
        "    if m == 'initialize':\n"
        "        res = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'echo', 'version': '1'}}\n"
        "    elif m == 'tools/list':\n"
        "        res = {'tools': [{'name': 'ping', 'description': 'ping', 'inputSchema': {'type': 'object'}}]}\n"
        "    else:\n"
        "        res = {'content': [{'type': 'text', 'text': 'pong'}]}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    (tmp_path / ".vibe").mkdir()
    (tmp_path / ".vibe" / "config.toml").write_text(
        f'[[mcp_servers]]\nname = "echo"\ntransport = "stdio"\n'
        f"command = {json.dumps(sys.executable)}\n"
        f"args = [{json.dumps(str(mcp_script))}]\n"
    )
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    before = _live_ids(UnifiedSessionContext, AgentManager, ToolManager)
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(
                    cwd=str(tmp_path), auto_approve=True, trust_workspace=True
                )
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        sub = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain = asyncio.create_task(_drain(sub.events))
        try:
            await asyncio.sleep(0.2)
            counts = _count_new(
                before, UnifiedSessionContext, AgentManager, ToolManager
            )
            assert counts[UnifiedSessionContext] == 1
            assert counts[AgentManager] == 1
            assert counts[ToolManager] == 1
        finally:
            drain.cancel()
            with suppress(asyncio.CancelledError):
                await drain
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_replacing_subscription_before_iterating_new_one_keeps_new_stream_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F1: Calling subscribe() for sub2, then cancelling sub1 before iterating
    sub2.events, must not wipe sub2's _streams or _states.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        sub1 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain1 = asyncio.create_task(_drain(sub1.events))
        await asyncio.sleep(0.05)

        sub2 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain1.cancel()
        with suppress(asyncio.CancelledError):
            await drain1
        await asyncio.sleep(0.05)

        drain2 = asyncio.create_task(_drain(sub2.events))
        try:
            await asyncio.sleep(0.05)
            api_path = backend._api_path
            assert api_path is not None
            assert api_path._streams is not None
            assert backend.session_id in api_path._states
            await _start_turn(backend, "after replace")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        finally:
            drain2.cancel()
            with suppress(asyncio.CancelledError):
                await drain2
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_unsubscribed_session_keeps_single_stream_state_and_projection_and_no_standalone_feed_pump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Even before any client subscribes, a Session API session runs only one
    SessionApiStreams, one ApiSessionState, and one ApiHistoryProjection — and
    SessionApiFeed never spawns a second standalone pump.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    before = _live_ids(ApiSessionState, ApiHistoryProjection, SessionApiStreams)
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        await _start_turn(backend, "turn while unsubscribed")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)

        api_path = backend._api_path
        assert api_path is not None
        assert api_path._feed is not None
        assert not hasattr(api_path._feed, "_pump")
        assert api_path._pump is not None and not api_path._pump.done()

        counts = _count_new(
            before, ApiSessionState, ApiHistoryProjection, SessionApiStreams
        )
        assert counts[ApiSessionState] == 1
        assert counts[ApiHistoryProjection] == 1
        assert counts[SessionApiStreams] == 1
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_rewind_with_overlapping_subscriptions_resets_single_state_for_both_and_follower(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Rewinding while two overlapping subscriptions (full and truncated) are
    active resets the single shared root state for both clients and the follower.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("VIBE_SESSION_LOGGING_ENABLED", "true")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    before = _live_ids(ApiSessionState, ApiHistoryProjection, SessionApiStreams)
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        await _start_turn(backend, "first turn")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        res2 = await backend.start_turn(
            TurnStartParams(
                session_id=backend.session_id,
                message=[TextContentBlock(text="second turn")],
                client_user_message_id="u-2",
            )
        )
        if res2.after_response is not None:
            res2.after_response()
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)

        full_events: list[Any] = []
        trunc_events: list[Any] = []

        async def collect(events: Any, sink: list[Any]) -> None:
            async for event in events:
                sink.append(event)

        sub_full = await backend.subscribe(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=500)
            )
        )
        drain_full = asyncio.create_task(collect(sub_full.events, full_events))
        await asyncio.sleep(0.05)

        sub_trunc = await backend.subscribe(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=1)
            )
        )
        assert len(sub_trunc.snapshot.state.history or []) == 1
        drain_trunc = asyncio.create_task(collect(sub_trunc.events, trunc_events))
        try:
            await asyncio.sleep(0.05)
            await backend._rewind(
                SessionRewindParams(
                    session_id=backend.session_id,
                    entry_id="u-2",
                    restore_files=False,
                    inplace=True,
                )
            )
            await recorder.wait_for(lambda: recorder.resets == 1)

            counts = _count_new(
                before, ApiSessionState, ApiHistoryProjection, SessionApiStreams
            )
            assert counts[ApiSessionState] == 1
            assert counts[ApiHistoryProjection] == 1
            assert counts[SessionApiStreams] == 1

            full_before = len(full_events)
            trunc_before = len(trunc_events)
            await _start_turn(backend, "after rewind")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 3)
            await backend._api_path.flush_events()  # type: ignore[union-attr]
            assert len(full_events) > full_before
            assert len(trunc_events) > trunc_before
        finally:
            drain_trunc.cancel()
            drain_full.cancel()
            with suppress(asyncio.CancelledError):
                await drain_trunc
            with suppress(asyncio.CancelledError):
                await drain_full
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_cancelled_subscribed_rewind_still_resets_state_and_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F4: If history_rewound() fires on a subscribed session without
    reset_after_rewind() completing, the shared state and ledger are still reset
    before history_reset() is reported.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("VIBE_SESSION_LOGGING_ENABLED", "true")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        sub = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain = asyncio.create_task(_drain(sub.events))
        try:
            await _start_turn(backend, "first turn")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
            res2 = await backend.start_turn(
                TurnStartParams(
                    session_id=backend.session_id,
                    message=[TextContentBlock(text="second turn")],
                    client_user_message_id="u-2",
                )
            )
            if res2.after_response is not None:
                res2.after_response()
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)

            api_path = backend._api_path
            assert api_path is not None

            async def cancelled_reset() -> None:
                raise asyncio.CancelledError

            monkeypatch.setattr(api_path, "reset_after_rewind", cancelled_reset)
            with suppress(asyncio.CancelledError):
                await backend._rewind(
                    SessionRewindParams(
                        session_id=backend.session_id,
                        entry_id="u-2",
                        restore_files=False,
                        inplace=True,
                    )
                )
            await recorder.wait_for(lambda: recorder.resets == 1)

            assert all(
                not (
                    isinstance(entry, PublicMessageEntry)
                    and entry.text == "second turn"
                )
                for entry in api_path._states[backend.session_id].history
            )
        finally:
            drain.cancel()
            with suppress(asyncio.CancelledError):
                await drain
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_closing_second_overlapping_subscription_keeps_first_subscribed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F5: Closing a second overlapping subscription must keep
    adapter._events_subscribed True while the first subscription is still active.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend

        sub1 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain1 = asyncio.create_task(_drain(sub1.events))
        await asyncio.sleep(0.05)

        sub2 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain2 = asyncio.create_task(_drain(sub2.events))
        await asyncio.sleep(0.05)

        drain2.cancel()
        with suppress(asyncio.CancelledError):
            await drain2
        await asyncio.sleep(0.05)

        try:
            assert backend._events_subscribed is True
        finally:
            drain1.cancel()
            with suppress(asyncio.CancelledError):
                await drain1
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_unsubscribed_turn_context_usage_is_preserved_on_read_and_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F8: A turn running while unsubscribed updates context usage on the
    standalone feed state, and shown_context() / subsequent read() must reflect it.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        # Subscribe, disconnect, then run a turn while unsubscribed.
        sub = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain = asyncio.create_task(_drain(sub.events))
        await asyncio.sleep(0.05)
        drain.cancel()
        with suppress(asyncio.CancelledError):
            await drain
        await asyncio.sleep(0.05)

        await _start_turn(backend, "unsubscribed turn")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)

        api_path = backend._api_path
        assert api_path is not None
        shown = api_path.shown_context()
        assert shown is not None and shown[0] > 0
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_truncated_history_limit_subscription_does_not_starve_follower(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F7: Subscribing with history_limit=1 on a multi-entry turn leaves
    SessionApiFeed on its full window rather than attaching to a truncated state.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        await _start_turn(backend, "turn one")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        api_path = backend._api_path
        assert api_path is not None
        root_state = api_path._states[backend.session_id]
        assert len(root_state.history) >= 2
        excluded_ids = {entry.id for entry in root_state.history[:-1]}

        sub = await backend.subscribe(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=1)
            )
        )
        assert len(sub.snapshot.state.history or []) == 1
        assert sub.snapshot.state.history_before_cursor is not None
        live_added_ids: list[str] = []

        async def collect() -> None:
            async for envelope in sub.events:
                if envelope.method == "history/entryAdded":
                    params = cast(Any, envelope.params)
                    live_added_ids.append(params.entry.id)

        drain = asyncio.create_task(collect())
        try:
            await asyncio.sleep(0.05)
            assert api_path._feed is not None
            assert not hasattr(api_path._feed, "_pump")
            await _start_turn(backend, "turn two")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
            await asyncio.wait_for(api_path.flush_events(), timeout=2.0)
            await asyncio.sleep(0.05)
            assert excluded_ids.isdisjoint(live_added_ids)
            assert live_added_ids
        finally:
            drain.cancel()
            with suppress(asyncio.CancelledError):
                await drain
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_closing_subscription_with_uniterated_or_truncated_sibling_keeps_follower_on_single_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Closing a subscription with an uniterated replacement or truncated sibling
    keeps the follower receiving turns on the single session-owned stream.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        sub1 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain1 = asyncio.create_task(_drain(sub1.events))
        await asyncio.sleep(0.05)

        # Create sub2 without iterating sub2.events, then close sub1.
        _sub2 = await backend.subscribe(
            SessionReadParams(session_id=backend.session_id)
        )
        drain1.cancel()
        with suppress(asyncio.CancelledError):
            await drain1
        await asyncio.sleep(0.05)

        api_path = backend._api_path
        assert api_path is not None
        assert api_path._feed is not None
        assert not hasattr(api_path._feed, "_pump")
        assert api_path._pump is not None and not api_path._pump.done()
        await _start_turn(backend, "still followed after sub1 exit")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)

        # Subscribe with a full stream (sub3) followed by a truncated sub4
        # (history_limit=1), then close sub3 while sub4 stays active.
        sub3 = await backend.subscribe(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=500)
            )
        )
        drain3 = asyncio.create_task(_drain(sub3.events))
        await asyncio.sleep(0.05)
        streams = api_path._streams
        assert streams is not None

        sub4 = await backend.subscribe(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=1)
            )
        )
        drain4 = asyncio.create_task(_drain(sub4.events))
        try:
            await asyncio.sleep(0.05)
            assert api_path._streams is streams

            drain3.cancel()
            with suppress(asyncio.CancelledError):
                await drain3
            await asyncio.sleep(0.05)
            assert api_path._streams is streams
            assert not hasattr(api_path._feed, "_pump")
            await _start_turn(backend, "followed during sub4")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
        finally:
            drain4.cancel()
            drain3.cancel()
            with suppress(asyncio.CancelledError):
                await drain4
            with suppress(asyncio.CancelledError):
                await drain3
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_closing_live_subscription_with_uniterated_replacement_does_not_strand_flush_or_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Closing an active subscription while a newer subscribe() has not started
    iterating must clear subscribed state so flush_events/read do not hang and
    the replacement can still activate when iterated later.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    answers = iter(["while-unsubscribed", "after-sub2-starts"])

    async def answer(action: Any, *_args: Any, **_kwargs: Any) -> Any:
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[RustTextContentBlock(text=next(answers))],
                finish_reason="stop",
                usage=_USAGE,
            ),
        )

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)

        sub1 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain1 = asyncio.create_task(_drain(sub1.events))
        await asyncio.sleep(0.05)

        sub2 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain1.cancel()
        with suppress(asyncio.CancelledError):
            await drain1
        await asyncio.sleep(0.05)

        api_path = backend._api_path
        assert api_path is not None
        assert backend._events_subscribed is False
        assert api_path._streams is not None

        await _start_turn(backend, "turn while sub2 uniterated")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)
        read_after = await asyncio.wait_for(
            backend.read(SessionReadParams(session_id=backend.session_id)), timeout=2.0
        )
        assert read_after.state.history

        sub2_events: list[Any] = []

        async def collect(events: Any) -> None:
            async for event in events:
                sub2_events.append(event)

        drain2 = asyncio.create_task(collect(sub2.events))
        try:
            await asyncio.sleep(0.05)
            assert backend._events_subscribed is True
            await _start_turn(backend, "turn after sub2 iterates")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
            await asyncio.wait_for(api_path.flush_events(), timeout=2.0)
            assert sub2_events
        finally:
            drain2.cancel()
            with suppress(asyncio.CancelledError):
                await drain2
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_superseded_and_uniterated_subscriptions_open_no_extra_streams_and_close_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """subscribe() reuses the single session-owned stream without opening extra
    SessionApiStreams; superseded uniterated subscriptions exit cleanly, and
    shutdown closes the session-owned stream.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    created: list[SessionApiStreams] = []
    original_start = SessionApiStreams.start

    async def tracked_start(self: SessionApiStreams, after_event_id: str) -> None:
        created.append(self)
        await original_start(self, after_event_id)

    monkeypatch.setattr(SessionApiStreams, "start", tracked_start)
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        assert len(created) == 1
        session_streams = created[0]

        sub1 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        sub2 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        assert len(created) == 1
        assert session_streams._stopped is False

        # Iterating the already-superseded subscription must exit cleanly.
        leftover = [event async for event in sub1.events]
        assert leftover == []

        # Closing without ever iterating sub2 closes the session-owned stream.
        await backend.shutdown()
        assert session_streams._stopped is True
        assert not session_streams._followers
        del sub2
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_batch_translation_error_fails_active_subscribers_without_stalling_follower(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """A translation failure propagates to active subscribers immediately
    instead of stalling them behind stream recovery, while keeping the
    session-owned stream and follower alive for subsequent turns.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None

        sub = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        original_root_update = api_path._root_update
        failed_once = False

        async def fail_first_update(
            state: Any, applied: Any, previous: Any
        ) -> tuple[list[Any], Any]:
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise ValueError("boom")
            return await original_root_update(state, applied, previous)

        monkeypatch.setattr(api_path, "_root_update", fail_first_update)

        async def consume() -> None:
            async for _event in sub.events:
                pass

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0.05)

        await _start_turn(backend, "first turn")
        with pytest.raises(ValueError, match="boom"):
            await asyncio.wait_for(consumer, timeout=5.0)
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)

        # The persistent stream stays alive: a second turn reaches the follower
        # and a newly attached subscriber.
        sub2 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        sub2_events: list[Any] = []

        async def collect() -> None:
            async for event in sub2.events:
                sub2_events.append(event)

        drain2 = asyncio.create_task(collect())
        try:
            await asyncio.sleep(0.05)
            await _start_turn(backend, "second turn")
            await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
            await asyncio.wait_for(api_path.flush_events(), timeout=2.0)
            assert sub2_events
        finally:
            drain2.cancel()
            with suppress(asyncio.CancelledError):
                await drain2
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_subagent_list_add_and_stream_failures_recover_on_single_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F2/F9: Failures in subagents/list, add_child on SUBAGENT_REGISTERED, and
    live child streams schedule recovery on SessionApiPath so subagents are
    re-adopted on the single SessionApiStreams.
    """
    import vibe.app_server._session_api_path as path_mod

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(path_mod, "_RETRY_SECONDS", 0.02)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    list_calls = 0
    original_list = SessionApiStreams._list_subagents

    async def flaky_list(self: SessionApiStreams) -> list[str]:
        nonlocal list_calls
        list_calls += 1
        if list_calls == 1:
            raise RuntimeError("transient list failure")
        return await original_list(self)

    monkeypatch.setattr(SessionApiStreams, "_list_subagents", flaky_list)
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None

        # Initial start failed subagents/list once; on_child_error triggers retry.
        deadline = asyncio.get_running_loop().time() + 2.0
        while list_calls < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        assert list_calls >= 2

        # Spawn a real subagent while add_child fails once on registration.
        add_attempts = 0
        original_add = SessionApiStreams.add_child

        async def flaky_add(
            self: SessionApiStreams, session_id: str, *, follow: bool = True
        ) -> Any:
            nonlocal add_attempts
            add_attempts += 1
            if add_attempts == 1:
                raise RuntimeError("transient add_child failure")
            return await original_add(self, session_id, follow=follow)

        monkeypatch.setattr(SessionApiStreams, "add_child", flaky_add)

        model = ScriptedModel({
            "SPAWN_CHILD": [
                ("run_typescript", {"code": spawn_only("worker", "CHILD_TASK")})
            ]
        })
        monkeypatch.setattr(_local_actions, "execute_completion", model)
        recorder = _Recorder()
        backend.session_follower.add_consumer(recorder)

        await _start_turn(backend, "SPAWN_CHILD")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)

        deadline = asyncio.get_running_loop().time() + 3.0
        while (
            len(api_path._states) < 2 and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.02)
        assert add_attempts >= 2
        child_ids = [sid for sid in api_path._states if sid != backend.session_id]
        assert len(child_ids) == 1
        child_id = child_ids[0]

        # Dropping the child's stream triggers on_child_error and re-opens it.
        streams = api_path._streams
        assert streams is not None
        monkeypatch.setattr(SessionApiStreams, "add_child", original_add)
        reopened = asyncio.Event()
        orig_commit = api_path._commit_child_state_locked

        def track_commit(cid: str, child_state: Any, *, has_history: bool) -> None:
            orig_commit(cid, child_state, has_history=has_history)
            if cid == child_id:
                reopened.set()

        monkeypatch.setattr(api_path, "_commit_child_state_locked", track_commit)
        from vibe.app_server._session_api_streams import _StreamEnded

        streams._end(_StreamEnded(child_id, RuntimeError("child stream dropped")))
        assert child_id not in streams._opened_children
        await asyncio.wait_for(reopened.wait(), timeout=2.0)
        assert child_id in streams._opened_children
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_stream_loss_resumes_from_cursor_and_gap_reports_unseen_and_reattaches_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F3/F8: Transient stream loss resumes from _last_root_event_id without
    re-reading root state and resets backoff after progress; SessionEventGapError
    re-reads, reports unseen entries + latest turn end + history reset, and
    re-attaches ApprovalGate.
    """
    from vibe.app_server._session_api_commands import SessionEventGapError
    import vibe.app_server._session_api_path as path_mod

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(path_mod, "_RETRY_SECONDS", 0.02)
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None

        await _start_turn(backend, "turn one")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        assert api_path._last_root_event_id is not None

        fake_gate = AsyncMock()
        api_path._gate = fake_gate

        read_calls = 0
        orig_read = api_path._read

        async def counted_read(session_id: str, limit: int) -> Any:
            nonlocal read_calls
            read_calls += 1
            return await orig_read(session_id, limit)

        monkeypatch.setattr(api_path, "_read", counted_read)

        # 1. Transient stream loss resumes from cursor without calling _read.
        streams = api_path._streams
        assert streams is not None
        from vibe.app_server._session_api_streams import _StreamEnded

        streams._queue.put_nowait(
            _StreamEnded(backend.session_id, RuntimeError("drop"))
        )
        deadline = asyncio.get_running_loop().time() + 2.0
        while (
            api_path._streams is None or api_path._streams is streams
        ) and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        assert api_path._streams is not None
        assert api_path._streams is not streams
        assert read_calls == 0
        assert fake_gate.attach.await_count >= 1

        # Subsequent turn arrives cleanly on the resumed stream (resets backoff).
        await _start_turn(backend, "turn two")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)

        # 2. Gap recovery re-reads, reports unseen entries/turn end/reset, and re-attaches gate.
        gate_before = fake_gate.attach.await_count
        streams2 = api_path._streams
        assert streams2 is not None
        # Simulate a turn completing while we inject a gap on the stream.
        streams2._queue.put_nowait(
            _StreamEnded(backend.session_id, SessionEventGapError("fell behind"))
        )
        await recorder.wait_for(lambda: recorder.resets >= 1)
        assert read_calls >= 1
        assert fake_gate.attach.await_count > gate_before
        assert api_path._streams is not None
        assert api_path._streams is not streams2
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_concurrent_ensure_following_and_recover_stream_opens_single_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F4: Concurrent ensure_following() and _recover_stream() serialize on
    _start_lock so only one SessionApiStreams stays open and none leaks.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    created: list[SessionApiStreams] = []
    orig_start = SessionApiStreams.start

    async def tracked_start(self: SessionApiStreams, after_event_id: str) -> None:
        created.append(self)
        await orig_start(self, after_event_id)

    monkeypatch.setattr(SessionApiStreams, "start", tracked_start)
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        old_streams = api_path._streams
        assert old_streams is not None
        await api_path._close_stream(old_streams)

        await asyncio.gather(
            api_path.ensure_following(), api_path._recover_stream(reset_history=True)
        )
        live = [s for s in created if not s._stopped]
        assert len(live) == 1
        assert live[0] is api_path._streams
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_unsubscribed_subagent_updates_refresh_child_states_for_read_and_subscribe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F5: A subagent that runs and finishes while no client is subscribed
    updates adapter._child_states so subsequent read() and subscribe() see its
    current summary rather than a stale initial state.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    model = ScriptedModel({
        "SPAWN_CHILD": [
            ("run_typescript", {"code": spawn_only("bg-worker", "CHILD_TASK")})
        ]
    })
    monkeypatch.setattr(_local_actions, "execute_completion", model)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None

        # Never subscribe before the turn; subagent spawns and completes unsubscribed.
        await _start_turn(backend, "SPAWN_CHILD")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)

        deadline = asyncio.get_running_loop().time() + 3.0
        while asyncio.get_running_loop().time() < deadline:
            read = await backend.read(SessionReadParams(session_id=backend.session_id))
            children = read.state.child_sessions or []
            if children and children[0].status.type == "idle":
                break
            await asyncio.sleep(0.05)

        read = await backend.read(SessionReadParams(session_id=backend.session_id))
        assert read.state.child_sessions
        assert read.state.child_sessions[0].status.type == "idle"

        sub = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        assert sub.snapshot.state.child_sessions
        assert sub.snapshot.state.child_sessions[0].status.type == "idle"
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_abandoned_pending_subscriber_detaches_and_narrow_overlap_preserves_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F7: An uniterated subscribe() detaches once its pending buffer cap is
    reached, and a second narrow subscribe() while a wider subscriber is active
    does not shrink adapter._translated_state beneath the active subscriber.
    """
    import vibe.app_server._session_api_path as path_mod

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(path_mod, "_PENDING_SUBSCRIBER_MAX_EVENTS", 2)
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None

        # 1. Abandoned uniterated subscribe() detaches once pending cap is hit.
        abandoned = await backend.subscribe(
            SessionReadParams(session_id=backend.session_id)
        )
        assert api_path._pending_subscriber is not None
        await _start_turn(backend, "turn one")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)
        assert api_path._pending_subscriber is None
        del abandoned

        # 2. Active full-window subscriber is not shrunk by a narrow second subscribe().
        sub_full = await backend.subscribe(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=200)
            )
        )
        drain_full = asyncio.create_task(_drain(sub_full.events))
        try:
            await asyncio.sleep(0.05)
            full_len = len(backend._translated_state.history or [])  # type: ignore[union-attr]
            assert full_len >= 2

            sub_narrow = await backend.subscribe(
                SessionReadParams(
                    session_id=backend.session_id, history=PageRequest(limit=1)
                )
            )
            assert len(sub_narrow.snapshot.state.history or []) == 1
            assert len(backend._translated_state.history or []) == full_len  # type: ignore[union-attr]
            assert api_path._client_window_anchor is None
        finally:
            drain_full.cancel()
            with suppress(asyncio.CancelledError):
                await drain_full
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_pump_closes_streams_when_root_stream_ends_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F8: When the root Session API stream ends cleanly (StopAsyncIteration),
    _pump_stream closes and clears self._streams so no follower tasks linger.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        streams = api_path._streams
        pump = api_path._pump
        assert streams is not None and pump is not None

        from vibe.app_server._session_api_streams import _StreamEnded

        streams._queue.put_nowait(_StreamEnded(backend.session_id, None))
        await asyncio.wait_for(pump, timeout=2.0)
        assert api_path._streams is None
        assert streams._stopped is True
        assert not streams._followers
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_inplace_rewind_coalesces_stream_reopen_and_emits_single_history_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """In-place rewind coalesces reset_after_rewind() and follower
    history_rewound() onto one stream reopen and one history_reset notification.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("VIBE_SESSION_LOGGING_ENABLED", "true")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None

        await _start_turn(backend, "first turn")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        res2 = await backend.start_turn(
            TurnStartParams(
                session_id=backend.session_id,
                message=[TextContentBlock(text="second turn")],
                client_user_message_id="u-2",
            )
        )
        if res2.after_response is not None:
            res2.after_response()
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)

        starts = 0
        orig_start = SessionApiStreams.start

        async def count_start(self: SessionApiStreams, after_event_id: str) -> None:
            nonlocal starts
            starts += 1
            await orig_start(self, after_event_id)

        monkeypatch.setattr(SessionApiStreams, "start", count_start)

        await backend._rewind(
            SessionRewindParams(
                session_id=backend.session_id,
                entry_id="u-2",
                restore_files=False,
                inplace=True,
            )
        )
        await recorder.wait_for(lambda: recorder.resets >= 1)
        await asyncio.sleep(0.05)
        assert starts == 1
        assert recorder.resets == 1
        assert all(
            entry.id != "u-2" for entry in api_path._states[backend.session_id].history
        )
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_child_recovery_does_not_lose_wakeups_before_install_or_mid_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """R2-F1: A child error raised while streams.start() is still installing
    self._streams, or while _recover_children() is mid-pass, sets the sticky
    _child_recovery_needed flag so no subagent is abandoned.
    """
    import vibe.app_server._session_api_path as path_mod

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(path_mod, "_RETRY_SECONDS", 0.01)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()

        # 1. Error scheduled while self._streams is None runs once streams install.
        old_streams = api_path._streams
        assert old_streams is not None
        await api_path._close_stream(old_streams)
        list_calls = 0
        orig_list = SessionApiStreams.list_subagents

        async def counted_list(self: SessionApiStreams) -> list[str]:
            nonlocal list_calls
            list_calls += 1
            if list_calls == 1:
                # Simulate a second child error arriving mid-recovery.
                api_path._schedule_child_recovery()
            return await orig_list(self)

        monkeypatch.setattr(SessionApiStreams, "list_subagents", counted_list)
        api_path._schedule_child_recovery()
        assert api_path._child_recovery_needed is True
        assert api_path._child_recovery is None

        await api_path.ensure_following()
        deadline = asyncio.get_running_loop().time() + 2.0
        while list_calls < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert list_calls >= 2

        # 2. Stream replacement while _recover_children is in flight still runs
        # recovery on the newly installed stream when _child_recovery_needed is set.
        in_flight = asyncio.Event()
        release = asyncio.Event()
        replaced_listed = asyncio.Event()
        stream_before = api_path._streams
        assert stream_before is not None

        async def slow_then_new_list(self: SessionApiStreams) -> list[str]:
            if self is stream_before:
                in_flight.set()
                await release.wait()
                return []
            replaced_listed.set()
            return await orig_list(self)

        monkeypatch.setattr(SessionApiStreams, "list_subagents", slow_then_new_list)
        api_path._schedule_child_recovery()
        await asyncio.wait_for(in_flight.wait(), timeout=2.0)
        await api_path._close_stream(stream_before)
        await api_path.ensure_following()
        api_path._schedule_child_recovery()
        release.set()
        await asyncio.wait_for(replaced_listed.wait(), timeout=2.0)
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_synthetic_approval_shown_does_not_overwrite_last_root_event_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """R2-F2: Injecting a synthetic APPROVAL_SHOWN batch must leave
    _last_root_event_id at the last real runtime event ID.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        before_cursor = api_path._last_root_event_id
        assert before_cursor is not None

        api_path._show_approval(backend.session_id, "cb-synthetic-1")
        streams = api_path._streams
        assert streams is not None
        await asyncio.wait_for(
            streams.wait_observed(
                backend.session_id, "cb-synthetic-1:vibe.approval_shown"
            ),
            timeout=2.0,
        )
        assert api_path._last_root_event_id == before_cursor
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_flush_events_waits_for_active_subscriber_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """flush_events() must not return until every active subscriber has
    consumed events enqueued ahead of the flush barrier.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None

        sub = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        gate = asyncio.Event()
        delivered: list[Any] = []
        first_seen = asyncio.Event()

        async def slow_consumer() -> None:
            async for event in sub.events:
                delivered.append(event)
                first_seen.set()
                await gate.wait()

        consumer = asyncio.create_task(slow_consumer())
        try:
            await asyncio.sleep(0.05)
            await _start_turn(backend, "hello")
            await asyncio.wait_for(first_seen.wait(), timeout=2.0)

            flush_task = asyncio.create_task(api_path.flush_events())
            await asyncio.sleep(0.05)
            # Consumer is blocked on gate, so flush_events() must still be waiting.
            assert not flush_task.done()

            gate.set()
            await asyncio.wait_for(flush_task, timeout=2.0)
            assert len(delivered) >= 2
        finally:
            gate.set()
            consumer.cancel()
            with suppress(asyncio.CancelledError):
                await consumer
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_cancelled_start_closes_streams_and_close_races_with_ensure_following(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """B1/B2: Cancelling ensure_following() during SessionApiStreams.start()
    closes the started stream tasks, and close() racing with ensure_following()
    never installs _streams or spawns _pump after shutdown.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        old_streams = api_path._streams
        assert old_streams is not None
        await api_path._close_stream(old_streams)

        # 1. Cancel during streams.start() must close the stream and its followers.
        started_ev = asyncio.Event()
        hold = asyncio.Event()
        created: list[SessionApiStreams] = []
        orig_start = SessionApiStreams.start

        async def blocking_start(self: SessionApiStreams, after_event_id: str) -> None:
            created.append(self)
            await orig_start(self, after_event_id)
            started_ev.set()
            await hold.wait()

        monkeypatch.setattr(SessionApiStreams, "start", blocking_start)
        task = asyncio.create_task(api_path.ensure_following())
        await asyncio.wait_for(started_ev.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert created[-1]._stopped is True
        assert not created[-1]._followers

        # 2. close() racing with ensure_following() leaves _streams and _pump None.
        started_ev.clear()
        task2 = asyncio.create_task(api_path.ensure_following())
        await asyncio.wait_for(started_ev.wait(), timeout=2.0)
        close_task = asyncio.create_task(api_path.close())
        await asyncio.sleep(0.02)
        hold.set()
        await asyncio.gather(task2, close_task)
        assert api_path._streams is None
        assert api_path._pump is None
        assert created[-1]._stopped is True
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_subscribe_widen_resets_in_place_when_caught_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Widening history in subscribe() while the stream is caught up to the
    widen read resets root state in place without tearing down SessionApiStreams.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None

        await _start_turn(backend, "turn one")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)

        # Simulate older history existing beyond the current loaded window while
        # the stream is caught up: widening resets state in place without churn.
        api_path._root_has_older = True
        old_streams = api_path._streams
        assert old_streams is not None
        sub = await backend.subscribe(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=500)
            )
        )
        assert api_path._streams is old_streams
        assert api_path._last_root_event_id is not None
        del sub
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_reset_reopens_stream_at_read_bookmark_when_stream_advanced_past_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """When _widen_root_history installs an earlier read after newer batches
    have already landed, it reopens SessionApiStreams at read.last_event_id so
    newer events replay onto root state without double-reporting to follower.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None

        await _start_turn(backend, "turn one")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)

        earlier_read, earlier_ext = await api_path._read(backend.session_id, 500)
        old_streams = api_path._streams
        assert old_streams is not None

        await _start_turn(backend, "turn two")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)
        assert api_path._last_root_event_id != earlier_read.last_event_id
        reported_before = len(recorder.entries)

        real_read = api_path._read
        returned = False

        async def earlier_widen_read(session_id: str, history_limit: int) -> Any:
            nonlocal returned
            if not returned and session_id == backend.session_id:
                returned = True
                return earlier_read, earlier_ext
            return await real_read(session_id, history_limit)

        monkeypatch.setattr(api_path, "_read", earlier_widen_read)
        api_path._root_has_older = True
        await api_path._widen_root_history(500, api_path._states[backend.session_id])

        assert api_path._streams is not None
        assert api_path._streams is not old_streams
        assert old_streams._stopped is True
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)
        texts = [
            block.text
            for entry in api_path._states[backend.session_id].history
            if isinstance(entry, PublicMessageEntry)
            for block in entry.content
            if isinstance(block, TextContentBlock)
        ]
        assert any("turn two" in text for text in texts)
        assert len(recorder.entries) == reported_before
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_subscribe_does_not_hold_batch_lock_across_goal_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """subscribe() must not hold _batch_lock across _settle_goal_turns_on_attach
    so the shared pump is never stalled while attaching.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None

        entered = asyncio.Event()
        release = asyncio.Event()
        lock_was_held: list[bool] = []
        cast(Any, backend._goal_clock.turns)["pending-turn"] = object()

        async def slow_settle(state: Any) -> Any:
            lock_was_held.append(api_path._batch_lock.locked())
            entered.set()
            await release.wait()
            backend._goal_clock.turns.pop("pending-turn", None)
            return state

        monkeypatch.setattr(backend, "_settle_goal_turns_on_attach", slow_settle)
        sub_task = asyncio.create_task(
            backend.subscribe(SessionReadParams(session_id=backend.session_id))
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        assert lock_was_held == [False]
        assert not api_path._batch_lock.locked()
        release.set()
        sub = await asyncio.wait_for(sub_task, timeout=2.0)
        del sub
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_rewind_reopen_dedupes_already_reported_post_bookmark_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """When history_rewound() reopens the stream at an earlier read, entries
    already reported by the old stream past that bookmark must not be duplicated,
    while subsequent new turns after the reset are still reported.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    answers = iter(["answer one", "answer two", "answer three"])

    async def answer(action: Any, *_args: Any, **_kwargs: Any) -> Any:
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[RustTextContentBlock(text=next(answers))],
                finish_reason="stop",
                usage=_USAGE,
            ),
        )

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    events_log: list[tuple[str, Any]] = []

    class _OrderedRecorder(_Recorder):
        def entry_reported(self, entry: PublicHistoryEntry) -> None:
            super().entry_reported(entry)
            if isinstance(entry, PublicMessageEntry):
                for block in entry.content:
                    if isinstance(block, TextContentBlock):
                        events_log.append(("entry", block.text))

        def history_reset(self) -> None:
            super().history_reset()
            events_log.append(("reset", None))

    recorder = _OrderedRecorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None
        assert api_path._feed is not None

        await _start_turn(backend, "turn one")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)

        earlier_read, earlier_ext = await api_path._read(backend.session_id, 500)

        await _start_turn(backend, "turn two")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)

        real_read = api_path._read
        returned = False

        async def rewind_read(session_id: str, history_limit: int) -> Any:
            nonlocal returned
            if not returned and session_id == backend.session_id:
                returned = True
                return earlier_read, earlier_ext
            return await real_read(session_id, history_limit)

        monkeypatch.setattr(api_path, "_read", rewind_read)
        await api_path._feed.history_rewound()
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)

        reset_indices = [i for i, (kind, _) in enumerate(events_log) if kind == "reset"]
        assert len(reset_indices) == 1
        after_reset = [
            text
            for kind, text in events_log[reset_indices[0] + 1 :]
            if kind == "entry" and isinstance(text, str)
        ]
        assert not any("turn two" in text for text in after_reset)

        await _start_turn(backend, "turn three")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 3)
        after_turn_three = [
            text
            for kind, text in events_log[reset_indices[0] + 1 :]
            if kind == "entry" and isinstance(text, str)
        ]
        assert any("turn three" in text for text in after_turn_three)
        assert any("answer three" in text for text in after_turn_three)
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_widen_and_rewind_reopen_reattaches_approval_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Reopening the stream for widening or rewind must reattach ApprovalGate."""
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None

        class _SpyGate:
            def __init__(self) -> None:
                self.attach = AsyncMock()
                self.close = AsyncMock()

        spy_gate = _SpyGate()
        api_path._gate = cast(Any, spy_gate)
        earlier_read, earlier_ext = await api_path._read(backend.session_id, 500)
        await _start_turn(backend, "advance")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)

        real_read = api_path._read
        returned = False

        async def older_widen_read(session_id: str, history_limit: int) -> Any:
            nonlocal returned
            if not returned and session_id == backend.session_id:
                returned = True
                return earlier_read, earlier_ext
            return await real_read(session_id, history_limit)

        monkeypatch.setattr(api_path, "_read", older_widen_read)
        api_path._root_has_older = True
        await api_path._widen_root_history(500, api_path._states[backend.session_id])
        assert spy_gate.attach.await_count == 1

        ok = await api_path._reset_root_for_follower_rewind()
        assert ok is True
        assert spy_gate.attach.await_count == 2
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_widen_with_stale_read_does_not_cancel_inflight_tool_bridge_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F1: Installing a widen read taken before a newer callback opened on the
    live stream must not cancel or blacklist that in-flight SessionToolBridge call.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None

        earlier_read, earlier_ext = await api_path._read(backend.session_id, 500)
        await _start_turn(backend, "advance")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        await asyncio.wait_for(api_path.flush_events(), timeout=2.0)

        called_found_open: list[str] = []
        called_opened: list[str] = []

        class _SpyBridge:
            def found_open(self, session_id: str, callbacks: Any) -> None:
                called_found_open.append(session_id)

            def opened(self, session_id: str, callback: Any) -> None:
                called_opened.append(callback.id)

            async def close(self) -> None:
                return None

        backend._tool_bridge = cast(Any, _SpyBridge())

        real_read = api_path._read
        returned = False

        async def older_widen_read(session_id: str, history_limit: int) -> Any:
            nonlocal returned
            if not returned and session_id == backend.session_id:
                returned = True
                return earlier_read, earlier_ext
            return await real_read(session_id, history_limit)

        monkeypatch.setattr(api_path, "_read", older_widen_read)
        api_path._root_has_older = True
        await api_path._widen_root_history(500, api_path._states[backend.session_id])
        assert called_found_open == []
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_stream_replacement_resolves_pending_reads_and_waits_on_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F3: Replacing SessionApiStreams resolves parked _pending_reads, and
    _wait_observed_current continues waiting on the replacement stream rather
    than returning early when the old stream stops.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None

        parked: asyncio.Future[int | PublicSessionState] = (
            asyncio.get_running_loop().create_future()
        )
        api_path._pending_reads["bookmark-before-swap"] = [parked]
        waiter = asyncio.create_task(api_path._wait_observed_current("future-target"))
        await asyncio.sleep(0.02)
        assert not waiter.done()

        await api_path._reset_root_for_follower_rewind()
        assert parked.done()
        await asyncio.sleep(0.02)
        assert not waiter.done()

        assert api_path._streams is not None
        api_path._streams.observed(backend.session_id, ["future-target"])
        await asyncio.wait_for(waiter, timeout=2.0)

        # A replacement stream installed from a read started AFTER target_seq
        # must also release _wait_observed_current without hanging forever.
        superseded_seq = api_path._next_read_seq()
        superseded_waiter = asyncio.create_task(
            api_path._wait_observed_current(
                "already-superseded-id", target_seq=superseded_seq
            )
        )
        await asyncio.sleep(0.02)
        assert not superseded_waiter.done()
        await api_path._reset_root_for_follower_rewind()
        await asyncio.wait_for(superseded_waiter, timeout=2.0)
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_failed_rewind_retry_emits_single_history_reset_and_handles_stream_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F4: A transient failure during follower rewind (read or stream start)
    retries cleanly via _reread_later and emits history_reset exactly once.
    """
    import vibe.app_server._session_api_follower as feed_mod

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(feed_mod, "_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(feed_mod, "_RETRY_MAX_SECONDS", 0.02)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None
        assert api_path._feed is not None

        orig_start = SessionApiStreams.start
        attempts = 0
        allow_retry = asyncio.Event()

        async def flaky_start(self: SessionApiStreams, after_event_id: str) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient stream start error")
            await allow_retry.wait()
            await orig_start(self, after_event_id)

        monkeypatch.setattr(SessionApiStreams, "start", flaky_start)
        await api_path._feed.history_rewound()
        assert recorder.resets == 0

        allow_retry.set()
        await recorder.wait_for(lambda: recorder.resets == 1)
        assert attempts >= 2
        assert recorder.resets == 1
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_child_error_on_replacement_stream_schedules_recovery_for_new_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F5: A subagent list/add failure on new_streams.start() while old_streams
    is still active must not be consumed by old_streams; recovery runs on new_streams.
    """
    import vibe.app_server._session_api_path as path_mod

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(path_mod, "_RETRY_SECONDS", 0.01)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        old_streams = api_path._streams
        assert old_streams is not None

        recovered_on: list[SessionApiStreams] = []
        orig_list = SessionApiStreams._list_subagents
        fail_once = True

        async def flaky_list(self: SessionApiStreams) -> list[str]:
            nonlocal fail_once
            if self is not old_streams and fail_once:
                fail_once = False
                raise RuntimeError("new stream child list failed")
            if self is not old_streams:
                recovered_on.append(self)
            return await orig_list(self)

        monkeypatch.setattr(SessionApiStreams, "_list_subagents", flaky_list)
        await api_path._reset_root_for_follower_rewind()
        new_streams = api_path._streams
        assert new_streams is not None and new_streams is not old_streams

        deadline = asyncio.get_running_loop().time() + 2.0
        while (
            new_streams not in recovered_on
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.01)
        assert new_streams in recovered_on
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_retiring_stream_error_does_not_fail_subscribers_on_replacement_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F6: An error dequeued from a retiring stream after self._streams moved
    to a replacement must return 'replaced' without failing active subscribers.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None

        class _FailingRetiringStreams:
            def __aiter__(self) -> Any:
                return self

            async def __anext__(self) -> Any:
                raise RuntimeError("retiring stream died")

        sub = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain = asyncio.create_task(_drain(sub.events))
        await asyncio.sleep(0.05)
        try:
            outcome, _ = await api_path._pump_one_stream(
                cast(Any, _FailingRetiringStreams()), logged=False
            )
            assert outcome == "replaced"
            assert api_path._subscribers
            assert all(q.error is None for q in api_path._subscribers)
        finally:
            drain.cancel()
            with suppress(asyncio.CancelledError):
                await drain
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_rewind_coalesces_even_if_event_lands_before_follower_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """F3: When reset_after_rewind() runs first and another event lands before
    follower.history_rewound() acquires _start_lock, generation coalescing must
    prevent a second stream reopen and duplicate history_reset.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    use_answering_model(monkeypatch)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    recorder = _Recorder()
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), trust_workspace=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        backend.session_follower.add_consumer(recorder)
        api_path = backend._api_path
        assert api_path is not None
        assert api_path._feed is not None

        api_path.expect_follower_rewind()
        await api_path.reset_after_rewind()
        assert recorder.resets == 0
        streams_after_reset = api_path._streams

        # A subsequent event lands before follower.history_rewound() runs.
        await _start_turn(backend, "post-rewind turn")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)

        await api_path._feed.history_rewound()
        assert api_path._streams is streams_after_reset
        assert recorder.resets == 1
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_last_subscriber_exit_serialized_with_replacement_subscribe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Exiting the last subscriber must not race a newly activating subscriber
    and overwrite _events_subscribed back to False.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend

        entered_finish = asyncio.Event()
        release_finish = asyncio.Event()
        real_finish = backend._finish_event_stream
        hold_once = True

        async def slow_finish(left_on_stream: Any = ()) -> None:
            nonlocal hold_once
            if hold_once:
                hold_once = False
                entered_finish.set()
                await release_finish.wait()
            await real_finish(left_on_stream)

        monkeypatch.setattr(backend, "_finish_event_stream", slow_finish)

        sub1 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain1 = asyncio.create_task(_drain(sub1.events))
        await asyncio.sleep(0.05)
        assert backend._events_subscribed is True

        drain1.cancel()
        await asyncio.wait_for(entered_finish.wait(), timeout=2.0)

        sub2 = await backend.subscribe(SessionReadParams(session_id=backend.session_id))
        drain2 = asyncio.create_task(_drain(sub2.events))
        await asyncio.sleep(0.05)

        release_finish.set()
        with suppress(asyncio.CancelledError):
            await drain1
        await asyncio.sleep(0.05)

        try:
            assert backend._events_subscribed is True
        finally:
            drain2.cancel()
            with suppress(asyncio.CancelledError):
                await drain2
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_live_subagent_registration_does_not_hold_batch_lock_during_add_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Processing a live SUBAGENT_REGISTERED batch must prefetch add_child
    outside _batch_lock so concurrent subscribe/attach never stalls on it.
    """
    from mistralai_vibe_local_harness.vibe._session_api_extensions import (
        SUBAGENT_REGISTERED,
        StreamBatch,
        VibeExtensionEvent,
    )
    from vibe.app_server._session_api_streams import SessionBatch

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        streams = api_path._streams
        assert streams is not None

        lock_held: list[bool] = []

        async def spy_add_child(child_id: str, *, follow: bool = True) -> Any:
            lock_held.append(api_path._batch_lock.locked())
            return None

        monkeypatch.setattr(streams, "add_child", spy_add_child)
        batch = SessionBatch(
            backend.session_id,
            StreamBatch(
                events=(
                    VibeExtensionEvent(
                        event_id="reg:1",
                        emitted_at=1,
                        session_id=backend.session_id,
                        type=SUBAGENT_REGISTERED,
                        data={"sessionId": "child-sub-1"},
                    ),
                )
            ),
        )
        await api_path._process_batch(streams, batch)
        assert lock_held == [False]
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_flush_events_and_read_cursor_return_immediately_during_stream_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """When _streams is None during transport-loss backoff, flush_events and
    _read_cursor must return immediately rather than hanging for the backoff.
    """
    from vibe.app_server import _session_api_path as path_mod
    from vibe.app_server._session_api_streams import _StreamEnded

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(path_mod, "_RETRY_SECONDS", 0.01)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        old_streams = api_path._streams
        assert old_streams is not None

        in_recovery = asyncio.Event()
        allow_recovery = asyncio.Event()
        real_recover = api_path._recover_stream

        async def gated_recover(*, reset_history: bool = False) -> None:
            in_recovery.set()
            await allow_recovery.wait()
            await real_recover(reset_history=reset_history)

        monkeypatch.setattr(api_path, "_recover_stream", gated_recover)

        old_streams._queue.put_nowait(
            _StreamEnded(backend.session_id, RuntimeError("drop"))
        )
        await asyncio.wait_for(in_recovery.wait(), timeout=2.0)
        assert api_path._streams is None

        backend._events_subscribed = True
        try:
            read_after, _ = await api_path._read(backend.session_id, 10)
            await asyncio.wait_for(api_path.flush_events(), timeout=0.5)
            await asyncio.wait_for(
                api_path._read_cursor(
                    read_after.last_event_id, target_seq=api_path._next_read_seq()
                ),
                timeout=0.5,
            )

            allow_recovery.set()
            deadline = asyncio.get_running_loop().time() + 2.0
            while (
                api_path._streams is None
                and asyncio.get_running_loop().time() < deadline
            ):
                await asyncio.sleep(0.02)
            assert api_path._streams is not None
            assert api_path._streams is not old_streams
        finally:
            backend._events_subscribed = False
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_close_finishes_closing_stream_followers_when_pump_cancelled_mid_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Cancelling _pump while _close_stream is awaiting streams.close() must not
    leak unfinished follower tasks when SessionApiPath.close() runs.
    """
    from vibe.app_server._session_api_streams import _StreamEnded

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        streams = api_path._streams
        assert streams is not None

        follower_cancelling = asyncio.Event()
        allow_follower_exit = asyncio.Event()
        follower_finished = asyncio.Event()

        async def slow_cleanup_follower() -> None:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                follower_cancelling.set()
                await allow_follower_exit.wait()
                follower_finished.set()
                raise

        streams._followers["child-slow-cleanup"] = asyncio.create_task(
            slow_cleanup_follower()
        )
        await asyncio.sleep(0)

        streams._queue.put_nowait(
            _StreamEnded(backend.session_id, RuntimeError("drop"))
        )
        await asyncio.wait_for(follower_cancelling.wait(), timeout=2.0)
        assert api_path._streams is None

        close_task = asyncio.create_task(api_path.close())
        await asyncio.sleep(0.05)
        assert not close_task.done()
        assert not follower_finished.is_set()

        allow_follower_exit.set()
        await asyncio.wait_for(close_task, timeout=2.0)
        assert follower_finished.is_set()
        assert not streams._followers
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_follower_receives_batch_arriving_during_path_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """A batch pumped after _commit_root_install_locked starts _pump and before
    ensure_following returns must not be dropped by SessionApiFeed.
    """
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        ApprovalCallback as ApiApprovalCallback,
        CallbackOpenedEvent,
        Event,
    )
    from mistralai_vibe_local_harness.vibe._session_api_extensions import StreamBatch
    from vibe.app_server._session_api_streams import SessionBatch

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None

        # Tear down the initial feed/stream so we can exercise a fresh path-backed
        # SessionApiFeed.start() whose _attach_gate yields while a live batch arrives.
        await backend.session_follower.close()
        old_streams = api_path._streams
        if old_streams is not None:
            await api_path._close_stream(old_streams)
        api_path._states.clear()

        opened_callbacks: list[str] = []

        class _CallbackFollower:
            def reports_baseline_turn(self, turn_id: str) -> bool:
                return False

            def report_entries(self, entries: Any) -> None:
                pass

            def baseline_turn_ended(self, ended: Any) -> None:
                pass

            def report_turn_end(self, ended: Any) -> None:
                pass

            def report_callback_opened(self, callback: Any, roots: Any) -> None:
                opened_callbacks.append(callback["id"])

            def report_callback_resolved(self, callback: Any) -> None:
                pass

            def report_state(self, state: Any) -> None:
                pass

            def report_history_reset(self) -> None:
                pass

        real_attach_gate = api_path._attach_gate
        injected = False

        async def attach_gate_with_live_batch() -> None:
            nonlocal injected
            if not injected:
                injected = True
                streams = api_path._streams
                assert streams is not None
                callback = ApiApprovalCallback(
                    id="cb-during-start",
                    turn_id="turn-1",
                    tool_call_id="tc-during-start",
                    name="file_system.read_file",
                    title="Approve read_file",
                    input={"path": "a.txt"},
                )
                streams.add(
                    SessionBatch(
                        backend.session_id,
                        StreamBatch(
                            events=(
                                Event(
                                    event_id="ev-cb-start",
                                    emitted_at=100,
                                    session_id=backend.session_id,
                                    payload=CallbackOpenedEvent(callback=callback),
                                ),
                            )
                        ),
                    )
                )
                await asyncio.wait_for(
                    streams.wait_observed(backend.session_id, "ev-cb-start"),
                    timeout=2.0,
                )
            await real_attach_gate()

        monkeypatch.setattr(api_path, "_attach_gate", attach_gate_with_live_batch)

        api_path._feed = None
        feed = api_path.follower_feed()
        await feed.start(cast(Any, _CallbackFollower()))
        assert opened_callbacks == ["cb-during-start"]
        await feed.close()
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_streams_close_from_cancelled_caller_awaits_all_followers_and_cleans_closing_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Calling _close_streams_instance from a cancelled task's except BaseException:
    handler must still await every follower and discard the stream from _closing_streams.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None

        streams = SessionApiStreams(api_path.commands.transport)
        finished: list[str] = []

        async def follower(name: str, delay: float) -> None:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await asyncio.sleep(delay)
                finished.append(name)
                raise

        streams._followers["child-1"] = asyncio.create_task(follower("child-1", 0.01))
        streams._followers["child-2"] = asyncio.create_task(follower("child-2", 0.03))
        await asyncio.sleep(0)

        entered = asyncio.Event()

        async def cancelled_caller() -> None:
            try:
                entered.set()
                await asyncio.Future()
            except BaseException:
                await api_path._close_streams_instance(streams)
                raise

        task = asyncio.create_task(cancelled_caller())
        await entered.wait()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)

        assert set(finished) == {"child-1", "child-2"}
        assert not streams._followers
        assert streams not in api_path._closing_streams
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_overlapping_fresh_read_recovery_does_not_hang_flush_or_read_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """When a fresh-read reinstall starts (allocating read_seq) while a live
    stream is active and flush_events or _read_cursor allocates target_seq after
    it, completing the reinstall must not leave flush_events or _read_cursor
    hanging on a skipped pre-reinstall event_id.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        old_streams = api_path._streams
        assert old_streams is not None

        in_reinstall_read = asyncio.Event()
        allow_reinstall_read = asyncio.Event()
        real_read = api_path._read
        gate_next_read = False

        async def gated_read(session_id: str, limit: int) -> Any:
            nonlocal gate_next_read
            if gate_next_read:
                gate_next_read = False
                in_reinstall_read.set()
                await allow_reinstall_read.wait()
            return await real_read(session_id, limit)

        monkeypatch.setattr(api_path, "_read", gated_read)
        gate_next_read = True

        # Start an overlapping fresh-read reinstall while old_streams is live.
        reinstall_task = asyncio.create_task(api_path.reset_after_rewind())
        await asyncio.wait_for(in_reinstall_read.wait(), timeout=2.0)
        assert api_path._streams is old_streams

        # Allocate target_seq AFTER reinstall already allocated its read_seq,
        # with an event_id that the replacement stream will never emit.
        backend._events_subscribed = True
        try:
            cursor_task = asyncio.create_task(
                api_path._read_cursor(
                    "ev-skipped-before-reinstall", target_seq=api_path._next_read_seq()
                )
            )
            wait_task = asyncio.create_task(
                api_path._wait_observed_current(
                    "ev-skipped-before-reinstall",
                    target_seq=api_path._next_read_seq(),
                    install_before=api_path._installed_read_seq,
                )
            )
            await asyncio.sleep(0.05)
            assert not cursor_task.done()
            assert not wait_task.done()

            allow_reinstall_read.set()
            await asyncio.wait_for(reinstall_task, timeout=2.0)
            await asyncio.wait_for(cursor_task, timeout=2.0)
            assert await asyncio.wait_for(wait_task, timeout=2.0) is False
        finally:
            backend._events_subscribed = False
    finally:
        await host.shutdown()
        await process.close()


def test_stale_widen_with_missing_after_id_does_not_emit_older_history() -> None:
    """When _report_unseen slices with after_id (widen) and after_id is absent
    from a stale reset snapshot, older pre-window history must not be emitted
    as live entries.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from vibe.app_server._session_api_follower import (
        PublicEntryGenerationStatus,
        SessionApiFeed,
    )

    def _entry(entry_id: str) -> Any:
        return SimpleNamespace(
            id=entry_id, generation_status=PublicEntryGenerationStatus.COMPLETED
        )

    commands = MagicMock()
    commands.transport.session_id = "sess-widen"
    feed = SessionApiFeed(
        "sess-widen",
        display_roots=lambda: (),
        public_turn=MagicMock(),
        start_path_stream=AsyncMock(),
        reset_path_state=AsyncMock(return_value=True),
    )
    reported_ids: list[str] = []
    follower = MagicMock()
    follower.report_entries.side_effect = lambda entries: reported_ids.extend(
        e.id for e in entries
    )
    feed._follower = follower

    # Prior window held only [e3, e4] (e1, e2 were older pre-window history).
    feed._ledger.reset([("e3", True), ("e4", True)])

    # Stale widen snapshot holds [e1, e2, e3] — missing tail e4.
    stale_state = MagicMock()
    stale_state.history = [_entry("e1"), _entry("e2"), _entry("e3")]
    stale_state.latest_turn_state = None
    stale_state.followed_state.return_value = MagicMock()

    feed.on_path_state_reset(
        stale_state, keep_reported=True, report_unseen=True, unseen_after_id="e4"
    )
    assert reported_ids == []


@pytest.mark.asyncio
async def test_child_recovery_commits_state_before_starting_child_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """_recover_children_once must commit _states[child_id] and notify the tool
    bridge with found_open BEFORE starting the child's live stream, so the
    concurrent pump can never dequeue and drop early child batches.
    """
    from unittest.mock import MagicMock

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        streams = api_path._streams
        assert streams is not None

        fake_read = await api_path._read(backend.session_id, 10)
        child_id = "child-recovered-order"
        observed_at_follow: list[tuple[bool, bool]] = []
        bridge_found: list[str] = []
        fake_bridge = MagicMock()
        fake_bridge.close = AsyncMock()
        fake_bridge.found_open.side_effect = lambda sid, _cbs: bridge_found.append(sid)
        backend._tool_bridge = fake_bridge

        monkeypatch.setattr(
            streams, "list_subagents", AsyncMock(return_value=[child_id])
        )
        orig_read_with_ext = streams._transport.read_with_extensions
        orig_read_stream = streams._transport.read_stream

        async def child_read_with_ext(params: Any) -> Any:
            if params.session_id == child_id:
                return fake_read
            return await orig_read_with_ext(params)

        async def empty_child_stream() -> Any:
            if False:
                yield None
            await asyncio.Future()

        def child_read_stream(params: Any) -> Any:
            if params.session_id == child_id:
                return empty_child_stream()
            return orig_read_stream(params)

        monkeypatch.setattr(
            streams._transport, "read_with_extensions", child_read_with_ext
        )
        monkeypatch.setattr(streams._transport, "read_stream", child_read_stream)

        orig_follow = streams._follow

        def spy_follow(session_id: str, after_event_id: str) -> None:
            if session_id == child_id:
                observed_at_follow.append((
                    child_id in api_path._states,
                    child_id in bridge_found,
                ))
            orig_follow(session_id, after_event_id)

        monkeypatch.setattr(streams, "_follow", spy_follow)

        outcome = await api_path._recover_children_once(streams)
        assert outcome == "ok"
        assert observed_at_follow == [(True, True)]
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_child_adoption_commit_rollback_and_gate_opened_at_and_recovery_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Failed child commit rolls back _child_states without opening orphan gate
    tasks, _recover_children_once catches commit errors to retry, and
    _gate_open_approvals forwards opened_at_ms from committed state.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        streams = api_path._streams
        assert streams is not None

        fake_read = await api_path._read(backend.session_id, 10)
        child_id = "child-commit-rollback"

        opened_approvals: list[Any] = []
        fake_gate = MagicMock()
        fake_gate.opened.side_effect = opened_approvals.append
        fake_gate.attach = AsyncMock()
        fake_gate.close = AsyncMock()
        api_path._gate = fake_gate

        monkeypatch.setattr(
            streams, "list_subagents", AsyncMock(return_value=[child_id])
        )
        orig_read_with_ext = streams._transport.read_with_extensions
        orig_read_stream = streams._transport.read_stream

        async def child_read_with_ext(params: Any) -> Any:
            if params.session_id == child_id:
                return fake_read
            return await orig_read_with_ext(params)

        async def empty_child_stream() -> Any:
            if False:
                yield None
            await asyncio.Future()

        def child_read_stream(params: Any) -> Any:
            if params.session_id == child_id:
                return empty_child_stream()
            return orig_read_stream(params)

        monkeypatch.setattr(
            streams._transport, "read_with_extensions", child_read_with_ext
        )
        monkeypatch.setattr(streams._transport, "read_stream", child_read_stream)

        from mistralai_vibe_local_harness.session_api.app_server.session.models import (
            ApprovalCallback,
        )

        cb = ApprovalCallback(
            id="cb-open-1",
            title="bash",
            turn_id="turn-1",
            tool_call_id="tc-1",
            tool_id="bash",
            name="bash",
            input={"command": "echo hi"},
        )
        read_with_cb = fake_read[0].model_copy(
            update={
                "state": fake_read[0].state.model_copy(
                    update={"active_callbacks": [cb]}
                )
            }
        )
        fake_read = (read_with_cb, fake_read[1])

        orig_emit = api_path._emit_adopted_child_events_locked
        fail_once = True

        def flaky_emit(cid: str, cread: Any, cstate: Any, **kw: Any) -> list[Any]:
            nonlocal fail_once
            if cid == child_id and fail_once:
                fail_once = False
                raise RuntimeError("transient emit failure")
            return orig_emit(cid, cread, cstate, **kw)

        monkeypatch.setattr(api_path, "_emit_adopted_child_events_locked", flaky_emit)

        outcome = await api_path._recover_children_once(streams)
        assert outcome == "retry"
        assert child_id not in api_path._states
        assert child_id not in backend._child_states
        assert opened_approvals == []

        orig_opened_at = api_path._callback_opened_at
        monkeypatch.setattr(
            api_path,
            "_callback_opened_at",
            lambda sid, cid: (
                123456
                if (sid == child_id and cid == "cb-open-1")
                else orig_opened_at(sid, cid)
            ),
        )
        outcome2 = await api_path._recover_children_once(streams)
        assert outcome2 == "ok"
        assert child_id in api_path._states
        assert len(opened_approvals) == 1
        assert opened_approvals[0].opened_at_ms == 123456
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_open_with_tool_bridge_does_not_block_on_initial_read_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Opening a session with a tool bridge must not await root/subagent reads
    inline or fail the open on a transient read error; background recovery
    retries and attaches the bridge.
    """
    from mistralai_vibe_local_harness.vibe._session_api_transport import (
        LocalSessionApiTransport,
    )
    from vibe.app_server import _session_api_path as path_mod

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(path_mod, "_RETRY_SECONDS", 0.01)

    orig_read = LocalSessionApiTransport.read_with_extensions
    allow_reads = asyncio.Event()
    failed_once = False

    async def gated_flaky_read(self: LocalSessionApiTransport, params: Any) -> Any:
        nonlocal failed_once
        await allow_reads.wait()
        if not failed_once:
            failed_once = True
            raise RuntimeError("transient initial read failure")
        return await orig_read(self, params)

    monkeypatch.setattr(
        LocalSessionApiTransport, "read_with_extensions", gated_flaky_read
    )

    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        # Must return even while read_with_extensions is still blocked!
        started = await asyncio.wait_for(
            host.start(
                SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
            ),
            timeout=2.0,
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        assert backend._tool_bridge is not None
        assert api_path._streams is None

        allow_reads.set()
        deadline = asyncio.get_running_loop().time() + 2.0
        while (
            api_path._streams is None and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.02)
        assert failed_once
        assert api_path._streams is not None
    finally:
        allow_reads.set()
        await host.shutdown()
        await process.close()


def _use_running_child_model(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> asyncio.Event:
    child_started = asyncio.Event()
    model = ScriptedModel({
        "SPAWN_CHILD": [("run_typescript", {"code": spawn_only(name, "CHILD_TASK")})]
    })

    async def complete(
        action: RustLLMCallAction,
        messages: list[Any],
        tools: object,
        config: object,
        **kwargs: Any,
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            child_started.set()
            # Keep the child resumable: shutdown cancels this unfinished call.
            await asyncio.Future[None]()
        return await model(action, messages, tools, config, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", complete)
    return child_started


@pytest.mark.asyncio
async def test_unsubscribed_session_without_bridge_defers_subagents_until_subscribe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """An unsubscribed session without a tool bridge or gate does not list or
    follow subagents until a client subscribes, then adopts them with full
    history on the same SessionApiStreams.
    """
    from vibe.app_server.protocol import SessionResumeParams

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    child_started = _use_running_child_model(monkeypatch, "deferred-worker")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        recorder = _Recorder()
        backend.session_follower.add_consumer(recorder)
        await _start_turn(backend, "SPAWN_CHILD")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        api_path = backend._api_path
        assert api_path is not None
        deadline = asyncio.get_running_loop().time() + 3.0
        while (
            len(api_path._states) < 2 and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.02)
        assert len(api_path._states) == 2
        session_id = backend.session_id
        await asyncio.wait_for(child_started.wait(), timeout=_TIMEOUT_S)
        await backend.shutdown()

        # Reopen without tool bridge (simulating follower-only / target-like unsubscribed open).
        monkeypatch.setattr(
            UnifiedHarnessBackendAdapter, "start_tool_bridge", AsyncMock()
        )
        list_calls = 0
        orig_list = SessionApiStreams._list_subagents

        async def count_list(self: SessionApiStreams) -> list[str]:
            nonlocal list_calls
            list_calls += 1
            return await orig_list(self)

        monkeypatch.setattr(SessionApiStreams, "_list_subagents", count_list)

        resumed = await host.resume(SessionResumeParams(session_id=session_id))
        reopened: UnifiedHarnessBackendAdapter = resumed.backend
        reopened_path = reopened._api_path
        assert reopened_path is not None
        await reopened_path.ensure_following()
        assert list_calls == 0
        assert list(reopened_path._states) == [session_id]
        initial_streams = reopened_path._streams
        assert initial_streams is not None
        assert not initial_streams.follow_children

        sub = await reopened.subscribe(SessionReadParams(session_id=session_id))
        assert list_calls >= 1
        assert len(reopened_path._states) == 2
        assert reopened_path._streams is initial_streams
        assert initial_streams.follow_children
        assert initial_streams.include_child_history
        assert sub.snapshot.state.child_sessions
        child_id = next(sid for sid in reopened_path._states if sid != session_id)
        assert any(
            isinstance(entry, PublicMessageEntry) and entry.text == "CHILD_TASK"
            for entry in reopened_path._states[child_id].history
        )
        await cast(Any, sub.events).aclose()
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_unsubscribed_session_with_bridge_skips_child_history_until_subscribe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """An unsubscribed session with a tool bridge reads subagents without
    history (history=None), then upgrades to full history on subscribe.
    """
    from mistralai_vibe_local_harness.vibe._session_api_transport import (
        LocalSessionApiTransport,
    )
    from vibe.app_server.protocol import SessionResumeParams

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    child_started = _use_running_child_model(monkeypatch, "thin-worker")
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True)
            )
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        recorder = _Recorder()
        backend.session_follower.add_consumer(recorder)
        await _start_turn(backend, "SPAWN_CHILD")
        await recorder.wait_for(lambda: len(recorder.turn_ends) == 1)
        api_path = backend._api_path
        assert api_path is not None
        deadline = asyncio.get_running_loop().time() + 3.0
        while (
            len(api_path._states) < 2 and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.02)
        child_id = next(sid for sid in api_path._states if sid != backend.session_id)
        session_id = backend.session_id
        await asyncio.wait_for(child_started.wait(), timeout=_TIMEOUT_S)
        await backend.shutdown()

        child_history_reads: list[bool] = []
        orig_read = LocalSessionApiTransport.read_with_extensions

        async def record_read(self: LocalSessionApiTransport, params: Any) -> Any:
            if self.session_id == session_id and params.session_id == child_id:
                child_history_reads.append(params.history is not None)
            return await orig_read(self, params)

        monkeypatch.setattr(
            LocalSessionApiTransport, "read_with_extensions", record_read
        )

        resumed = await host.resume(SessionResumeParams(session_id=session_id))
        reopened: UnifiedHarnessBackendAdapter = resumed.backend
        reopened_path = reopened._api_path
        assert reopened_path is not None
        await reopened_path.ensure_following()

        assert child_history_reads == [False]
        assert child_id in reopened_path._states
        # The live stream may already have delivered the resume checkpoint.
        assert not any(
            isinstance(entry, PublicMessageEntry)
            for entry in reopened_path._states[child_id].history
        )

        sub = await reopened.subscribe(SessionReadParams(session_id=session_id))
        assert child_history_reads == [False, True]
        assert any(
            isinstance(entry, PublicMessageEntry) and entry.text == "CHILD_TASK"
            for entry in reopened_path._states[child_id].history
        )
        await cast(Any, sub.events).aclose()
    finally:
        await host.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_already_waiting_flush_and_cursor_wake_immediately_on_stream_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Callers already waiting in _wait_observed_current or _read_cursor when
    the stream drops must wake immediately on _close_stream instead of hanging
    for the reconnect backoff.
    """
    from vibe.app_server import _session_api_path as path_mod
    from vibe.app_server._session_api_streams import _StreamEnded

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(path_mod, "_RETRY_SECONDS", 30.0)
    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(
        process.connector_catalog, "resolve_catalog", AsyncMock(return_value=None)
    )
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
        )
        backend: UnifiedHarnessBackendAdapter = started.backend
        api_path = backend._api_path
        assert api_path is not None
        await api_path.ensure_following()
        streams = api_path._streams
        assert streams is not None

        backend._events_subscribed = True
        try:
            wait_task = asyncio.create_task(
                api_path._wait_observed_current(
                    "ev-never-arrives",
                    target_seq=api_path._next_read_seq(),
                    install_before=api_path._installed_read_seq,
                )
            )
            cursor_task = asyncio.create_task(
                api_path._read_cursor(
                    "ev-never-arrives", target_seq=api_path._next_read_seq()
                )
            )
            await asyncio.sleep(0.05)
            assert not wait_task.done()
            assert not cursor_task.done()

            streams._queue.put_nowait(
                _StreamEnded(backend.session_id, RuntimeError("transport dropped"))
            )
            assert await asyncio.wait_for(wait_task, timeout=0.5) is True
            await asyncio.wait_for(cursor_task, timeout=0.5)
        finally:
            backend._events_subscribed = False
    finally:
        await host.shutdown()
        await process.close()


async def _drain(events: Any) -> None:
    async for _event in events:
        pass
