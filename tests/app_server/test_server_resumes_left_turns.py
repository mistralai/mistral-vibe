"""A client that opts in at ``initialize`` has the app server resume the turns
its owner left mid-flight, with no ``session/resume`` of its own.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, asynccontextmanager
import json
import os
from pathlib import Path
import shutil
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResultToolCallPart,
    RustLLMCallAction,
    RustTextContentBlock,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    Event,
    TurnTerminatedEvent,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    EventsReadParams,
    SessionReadParams as ApiSessionReadParams,
    SessionReadResponse as ApiSessionReadResponse,
)
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    StreamBatch,
    VibeSessionReadResponse,
)
from mistralai_vibe_local_harness.vibe._session_api_transport import (
    LocalSessionApiTransport,
)
from tests.app_server._session_api_harness import model_answer
from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    OTHER_USER,
    _answer_at_once,
    _answer_then_hold,
    _left_mid_turn_by,
    _Multiplexed,
    _pausable_stores,
    _persist_sessions,
    _read_once_idle,
)
from tests.app_server.test_parked_sessions import _browser_tools
from tests.stubs.local_sandbox import build_trusted_project
from tests.stubs.subagent_programs import spawn_only
from vibe.app_server import _left_turns, _session_api_path
from vibe.app_server._connection_protocol import InitializeParams
from vibe.app_server._left_turns import (
    LeftKind,
    LeftTurnAction,
    list_on_own_channel,
    resume_on_own_channel,
)
from vibe.app_server._open_options import load_open_options
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._scheduled_loop_registry import (
    LoopWakeResult,
    fire_loop_on_own_channel,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.multiplex import ChannelOpen, serve_multiplexed
from vibe.app_server.transport import JsonRpcTransport, memory_transport_pair
from vibe.core.agents.models import ApprovalPolicyName
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.trusted_folders import trusted_folders_manager

_local_actions = pytest.importorskip("mistralai_vibe_local_harness.vibe._local_actions")


class _Resuming(_Multiplexed):
    """A multiplexed app server whose channels resume their owner's left
    turns, as the production entry point builds them.
    """

    def __init__(
        self,
        process_services: ProcessServices,
        gate: asyncio.Event | None = None,
        *,
        stuck: bool = False,
    ) -> None:
        self.client, transport = memory_transport_pair()
        self.resuming = asyncio.Event()
        self.listing = asyncio.Event()
        self.servers: list[Any] = []
        self.answered_when_listing: bool | None = None

        async def factory(
            channel: JsonRpcTransport,
            _options: ChannelOpen | None,
            left_turn_session: str | None = None,
        ) -> Any:
            server = await create_harness_server(
                channel,
                transport_kind="stdio",
                process=HarnessProcess(services=process_services),
                open_sessions=process_services.open_sessions,
                left_turns=process_services.left_turns,
                scheduled_loops=process_services.scheduled_loops,
                open_left_turn_channel=open_channel,
                open_loop_channel=open_loop_channel,
                list_on_own_channel=list_left,
                left_turn_session=left_turn_session,
            )
            self.servers.append(server)
            return server

        async def create_own(channel: JsonRpcTransport, session_id: str) -> Any:
            return await factory(channel, None, session_id)

        async def serve_own(channel: JsonRpcTransport, session_id: str) -> None:
            server = await create_own(channel, session_id)
            await server.serve()

        async def serve_listing(channel: JsonRpcTransport) -> None:
            server = await factory(channel, None)
            await server.serve()

        async def list_left(params: InitializeParams, kind: LeftKind) -> list[str]:
            if self.answered_when_listing is None:
                self.answered_when_listing = self.servers[
                    0
                ]._server._first_listing_answered.is_set()
            self.listing.set()
            return await list_on_own_channel(serve_listing, params, kind)

        async def open_channel(
            params: InitializeParams, session_id: str, left_turn: LeftTurnAction
        ) -> None:
            self.resuming.set()
            while gate is not None and not gate.is_set():
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    # A stuck resume does not even end at its deadline.
                    if not stuck:
                        raise
            await resume_on_own_channel(serve_own, params, session_id, left_turn)

        async def open_loop_channel(
            params: InitializeParams,
            session_id: str,
            *,
            interrupt_left_turn: bool = False,
        ) -> LoopWakeResult:
            self.resuming.set()
            while gate is not None and not gate.is_set():
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    if not stuck:
                        raise
            return await fire_loop_on_own_channel(
                create_own, params, session_id, interrupt_left_turn=interrupt_left_turn
            )

        self._started = asyncio.Event()

        async def serve() -> None:
            # As the multiplexed entry point does, before any channel.
            await process_services.turns_in_flight_peers.start()
            self._started.set()
            await serve_multiplexed(transport, factory)

        self._serving = asyncio.create_task(serve())
        self._incoming = self.client.messages()
        self._request_id = 0

    async def started(self) -> None:
        await asyncio.wait_for(self._started.wait(), 10)


async def _open_resuming(
    server: _Multiplexed,
    channel: str,
    owner: dict[str, Any],
    credentials: str | None = None,
    client_tools: dict[str, Any] | None = None,
) -> None:
    capabilities: dict[str, Any] = {"resumeLeftTurns": True, **(client_tools or {})}
    if credentials is not None:
        capabilities["platformCredentials"] = {
            "version": 1,
            "kind": "oauth_access_token",
            "lifetime": credentials,
        }
    await server.rpc(
        channel,
        "initialize",
        {
            "clientInfo": {
                "name": "restart-test",
                "version": "1",
                "entrypoint": owner["entrypoint"],
            },
            "account": owner["account"],
            "capabilities": capabilities,
        },
    )
    await server.client.send({
        "channelId": channel,
        "message": {"jsonrpc": "2.0", "method": "initialized", "params": {}},
    })


def second_lender(process_services: ProcessServices) -> Any:
    """The one channel lending in the process, so a test can withdraw it."""
    lenders = process_services.platform_credential_lenders
    (entries,) = lenders._lenders.values()
    (entry,) = entries
    return entry.provider


async def _until_completed(server: _Multiplexed, channel: str, session_id: str) -> Any:
    for _ in range(500):
        read = await server.rpc(channel, "session/read", {"sessionId": session_id})
        turns = read["state"].get("turns") or []
        if turns and turns[-1]["status"] == "completed":
            return read
        await asyncio.sleep(0.02)
    raise AssertionError("the left turn was never carried on")


def _hold_in_startup_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold LeftTurns in startup grace: it waits for the channel's first
    listing to be answered, then for a stop, and lists nothing meanwhile.

    The grace only starts if that listing is answered within
    ``LISTING_GRACE_S``, which the autouse fixture zeroes, so this sets both.
    """
    monkeypatch.setattr(_left_turns, "STARTUP_GRACE_S", 60.0)
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 60.0)


@pytest.mark.asyncio
async def test_the_server_lists_left_turns_once_the_channel_s_first_listing_is_answered(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: a turn alice's app server left, and a grace longer than the test.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 60.0)
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)

    # Do: her Desktop lists its sessions.
    await second.rpc("1", "session/list", {"limit": 20})
    read = await _until_completed(second, "1", session_id)
    await second.close()

    # Assert: the server listed left turns only once hers was answered.
    assert second.answered_when_listing is True
    assert [turn["status"] for turn in read["state"]["turns"]] == ["completed"]


@pytest.mark.asyncio
async def test_a_bookkeeping_listing_does_not_let_the_server_list_left_turns(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 60.0)
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)

    # Do: her Desktop first looks sessions up for itself, then lists them.
    await second.rpc("1", "session/list", {"owesReply": True, "limit": 20})
    await second.rpc("1", "session/list", {"interrupted": True, "limit": 20})
    await second.rpc("1", "session/list", {"sessionIds": [session_id], "limit": 20})
    after_bookkeeping = second.servers[0]._server._first_listing_answered.is_set()
    await second.rpc("1", "session/list", {"limit": 20})
    read = await _until_completed(second, "1", session_id)
    await second.close()

    # Assert: only her listing of sessions released the server's own.
    assert not after_bookkeeping
    assert second.answered_when_listing is True
    assert [turn["status"] for turn in read["state"]["turns"]] == ["completed"]


@pytest.mark.asyncio
async def test_a_failed_first_listing_also_lets_the_server_list_left_turns(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 60.0)
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)

    # Do: her first listing is refused.
    refused = await second.request("1", "session/list", {"limit": "many"})
    read = await _until_completed(second, "1", session_id)
    await second.close()

    # Assert
    assert "error" in refused
    assert [turn["status"] for turn in read["state"]["turns"]] == ["completed"]


@pytest.mark.asyncio
async def test_a_channel_that_never_lists_has_its_left_turns_resumed_after_the_grace(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 0.5)

    # Do: the channel opts in and lists nothing.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    read = await _until_completed(second, "1", session_id)
    await second.close()

    # Assert
    assert [turn["status"] for turn in read["state"]["turns"]] == ["completed"]


@pytest.mark.asyncio
async def test_the_server_carries_on_its_owner_s_left_turn_without_a_resume(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: a turn alice's app server left waiting on its model call.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)

    # Do: her Desktop connects again and opts in; it resumes nothing itself.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    read = await _until_completed(second, "1", session_id)
    await second.close()

    # Assert
    assert [turn["status"] for turn in read["state"]["turns"]] == ["completed"]


@pytest.mark.asyncio
async def test_a_resumed_left_turn_notifies_session_states_running_then_idle(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session left mid-turn before restart, with the restarted
    model call gated so it stays running until released.
    *Do*: Desktop connects with ``resumeLeftTurns`` and ``sessionStates``;
    after the first ``session/states/changed`` notice, list the session, then
    let the turn complete and list again after the next notice.
    *Assert*: The first notice carries ``sessionId`` while ``session/list``
    reports ``running``, and the second arrives when the turn settles to
    ``idle``.
    """
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    release_model = asyncio.Event()

    async def gated_answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        await release_model.wait()
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", gated_answer)

    second = _Resuming(process_services)
    try:
        await _open_resuming(second, "1", DESKTOP, client_tools={"sessionStates": True})

        before_resume = await second.rpc(
            "1", "session/list", {"sessionIds": [session_id], "limit": 1}
        )
        assert before_resume["items"][0]["status"]["type"] == "running"

        first_notice = await second._next(
            "1",
            lambda msg: (
                msg.get("method") == "session/states/changed"
                and msg.get("params") == {"sessionId": session_id}
            ),
        )
        while_running = await second.rpc(
            "1", "session/list", {"sessionIds": [session_id], "limit": 1}
        )
        assert first_notice["params"] == {"sessionId": session_id}
        assert while_running["items"][0]["status"]["type"] == "running"

        release_model.set()
        second_notice = await second._next(
            "1", lambda msg: msg.get("method") == "session/states/changed"
        )
        after_finish = await second.rpc(
            "1", "session/list", {"sessionIds": [session_id], "limit": 1}
        )
        assert second_notice["params"] == {"sessionId": session_id}
        assert after_finish["items"][0]["status"]["type"] == "idle"
    finally:
        release_model.set()
        await second.close()


@pytest.mark.asyncio
async def test_the_server_leaves_another_owner_s_turn_alone(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: a turn alice left.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    sent: list[str] = []

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        sent.append(action.action_id)
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)

    # Do: bob connects and opts in.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", OTHER_USER)
    await asyncio.sleep(0.5)

    # Assert: nothing ran; alice's own resume still finds it.
    assert sent == []
    await second.open("2", **DESKTOP)
    listed = await second.rpc("2", "session/list", {"interrupted": True})
    await second.close()
    assert [item["id"] for item in listed["items"]] == [session_id]


@pytest.mark.asyncio
async def test_without_the_capability_the_server_resumes_nothing(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    sent: list[str] = []

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        sent.append(action.action_id)
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)

    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)
    await asyncio.sleep(0.5)
    listed = await second.rpc("1", "session/list", {"interrupted": True})
    await second.close()

    assert sent == []
    assert [item["id"] for item in listed["items"]] == [session_id]


async def _until_running_with_no_client(server: _Multiplexed, channel: str) -> Any:
    for _ in range(500):
        read = await server.rpc(channel, "session/leftTurns/read", {})
        if [turn["state"] for turn in read["turns"]] == ["running"]:
            return read
        await asyncio.sleep(0.02)
    raise AssertionError("the left turn never ran with no client")


@pytest.mark.asyncio
async def test_the_owner_reads_and_stops_the_left_turns_the_server_carries_on(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's left turn, carried on by the server, waits on its model.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    read = await _until_running_with_no_client(second, "1")

    # Do: her Desktop stops the left turns.
    stopped = await second.rpc("1", "session/leftTurns/interrupt", {})

    # Assert: it was running, and is now interrupted; reopening shows it so.
    assert read == {
        "status": "listed",
        "turns": [{"sessionId": session_id, "state": "running"}],
    }
    assert stopped == {
        "status": "listed",
        "turns": [{"sessionId": session_id, "outcome": "interrupted"}],
    }
    await second.open("2", **DESKTOP)
    resumed = await second.rpc("2", "session/resume", {"sessionId": session_id})
    await second.close()
    assert resumed["state"]["turns"][-1]["status"] == "interrupted"


@pytest.mark.asyncio
async def test_the_owner_marks_a_left_turn_the_server_carries_on_seen(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's left turn, carried on by the server, waits on its model.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_running_with_no_client(second, "1")

    # Do: her Desktop shows the session, so marks it seen.
    await second.open("2", **DESKTOP)
    marked = await second.request("2", "session/markAsSeen", {"sessionId": session_id})
    await second.close()

    # Assert: the server, which holds the session, stored the mark.
    assert "error" not in marked, marked
    meta = tmp_path / "dead" / "unified" / session_id / "meta.json"
    assert json.loads(meta.read_text(encoding="utf-8"))["seen_at"]


@pytest.mark.asyncio
async def test_another_owner_neither_reads_nor_stops_them(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    _calls, _session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_running_with_no_client(second, "1")
    await _open_resuming(second, "2", OTHER_USER)

    read = await second.rpc("2", "session/leftTurns/read", {})
    stopped = await second.rpc("2", "session/leftTurns/interrupt", {})

    assert read["turns"] == []
    assert stopped["turns"] == []
    assert [
        turn["state"]
        for turn in (await second.rpc("1", "session/leftTurns/read", {}))["turns"]
    ] == ["running"]
    await second.close()


@pytest.mark.asyncio
async def test_a_chat_opened_on_a_turn_the_server_carries_on_attaches_to_it(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's left turn runs with no client, its model call held.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_running_with_no_client(second, "1")

    # Do: she opens the chat, as Desktop does, on the same process.
    await _open_resuming(second, "2", DESKTOP)
    resumed = await second.rpc("2", "session/resume", {"sessionId": session_id})

    # Assert: the same turn, still running, now with a client.
    read = await second.rpc("1", "session/leftTurns/read", {})
    await second.close()
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"
    assert read["turns"] == []


@pytest.mark.asyncio
async def test_a_chat_declaring_other_client_tools_attaches_to_a_left_turn(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server carries on alice's left turn with the client tools
    # her Desktop declared at startup: none.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_running_with_no_client(second, "1")

    # Do: her Desktop now declares browser tools, and she opens the chat.
    await _open_resuming(second, "2", DESKTOP, client_tools=_browser_tools(tmp_path))
    resumed = await second.request("2", "session/resume", {"sessionId": session_id})

    # Assert: the same turn, still running, now with her client.
    await second.close()
    assert "error" not in resumed, resumed
    assert resumed["result"]["state"]["turns"][-1]["status"] == "in_progress"


@pytest.mark.asyncio
async def test_a_chat_attached_to_the_server_s_resumed_turn_takes_its_pasted_image(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's left turn runs with no client; she pasted an image,
    # which Desktop saved in its attachments folder, outside the project.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    _model_reads_images(monkeypatch)
    attachments = tmp_path_factory.mktemp("code-attachments")
    image = attachments / "pasted.png"
    image.write_bytes(_PNG)
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_running_with_no_client(second, "1")

    # Do: she opens the chat, as Desktop does, and sends the image.
    await _open_resuming(second, "2", DESKTOP)
    await second.rpc(
        "2",
        "session/resume",
        {
            "sessionId": session_id,
            "agentConfig": {
                "cwd": str(tmp_path),
                "workspaceRoots": [str(tmp_path), str(attachments)],
            },
        },
    )
    queued = await second.request(
        "2", "session/turn/enqueue", _image_entry(session_id, image)
    )
    await second.close()

    # Assert
    assert "error" not in queued, queued


_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)


def _model_reads_images(monkeypatch: pytest.MonkeyPatch) -> None:
    # No image description: the image reaches the session as Desktop's
    # default model gets it.
    monkeypatch.setattr(
        VibeConfigSchema, "get_vision_fallback_model", lambda _self: None
    )


def _image_entry(session_id: str, image: Path) -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "entries": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look"},
                    {
                        "type": "image",
                        "uri": image.as_uri(),
                        "mediaType": "image/png",
                        "altText": image.name,
                    },
                ],
            }
        ],
    }


async def _left_mid_turn_in(
    project: Path,
    agent_config: dict[str, Any],
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> str:
    """A session Desktop opened in ``project`` with ``agent_config``, whose
    turn waits on its model call when its app server dies.
    """
    calls = _answer_then_hold(monkeypatch)
    calls[0].set()
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **DESKTOP)
    started = await first.rpc(
        "1", "session/start", {"agentConfig": {"cwd": str(project), **agent_config}}
    )
    session_id = started["state"]["session"]["id"]
    await first.turn("1", session_id, "work on it")
    await asyncio.wait_for(calls[1].wait(), timeout=10)
    shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    await first.close()
    _persist_sessions(config_dir, tmp_path, "dead")
    # The dead process's session-scoped trust died with it.
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])
    return session_id


def _recording_model_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def answer(
        action: Any, _messages: Any, _tools: Any, config: Any, **_: Any
    ) -> Any:
        calls.append(config)
        return await _answer_at_once(action)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    return calls


def _project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    project = tmp_path_factory.mktemp("project").resolve()
    (project / ".vibe").mkdir()
    (project / ".vibe" / "config.toml").write_text(
        '[[models]]\nname = "mistral-vibe-cli-latest"\nprovider = "mistral"\n'
        'alias = "devstral-latest"\ntemperature = 0.37\n'
    )
    return project


@pytest.mark.asyncio
async def test_the_server_resumes_a_left_turn_with_its_client_s_open_options(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: Desktop opened the session trusting its untrusted project, with
    # another root beside it; its turn was left mid-flight.
    project = _project(tmp_path_factory)
    extra = tmp_path_factory.mktemp("extra-root").resolve()
    session_id = await _left_mid_turn_in(
        project,
        {"workspaceRoots": [str(project), str(extra)], "trustWorkspace": True},
        config_dir,
        tmp_path,
        monkeypatch,
        process_services,
    )
    calls = _recording_model_calls(monkeypatch)

    # Do: the server alone carries the turn on.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_completed(second, "1", session_id)
    await second.close()

    # Assert: it ran with the project's config and the client's folder, both
    # from the client's saved options; the runtime's store keeps no folders.
    config = calls[0]
    saved = next((tmp_path / "dead").rglob("open_options.json"))
    assert config.temperature == 0.37
    assert extra in config.workspace.roots
    assert json.loads(saved.read_text())["options"]["workspace_roots"] == [str(extra)]
    assert "widened_roots" not in _stored_metadata(saved.parent)


@pytest.mark.asyncio
async def test_the_server_resumes_a_left_turn_without_the_folders_its_client_withdrew(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: An older Desktop opened the session with its shared
        attachments folder, which holds every session's attachments, beside
        the session's own folder inside it; the session's turn was left
        mid-flight.
    *Do*: Desktop connects again, withdrawing the shared folder, and the
        server alone carries the turn on.
    *Assert*: The turn runs with the session's own folder but not the shared
        one, and the saved options stay as the client chose them.
    """
    project = _project(tmp_path_factory)
    shared = tmp_path_factory.mktemp("code-attachments").resolve()
    own = shared / "session-a"
    own.mkdir()
    session_id = await _left_mid_turn_in(
        project,
        {"workspaceRoots": [str(project), str(shared), str(own)]},
        config_dir,
        tmp_path,
        monkeypatch,
        process_services,
    )
    saved = next((tmp_path / "dead").rglob("open_options.json"))
    chosen = saved.read_bytes()
    calls = _recording_model_calls(monkeypatch)

    second = _Resuming(process_services)
    await _open_resuming(
        second, "1", DESKTOP, client_tools={"withdrawnRoots": [str(shared)]}
    )
    await _until_completed(second, "1", session_id)
    await second.close()

    roots = calls[0].workspace.roots
    assert own in roots
    assert shared not in roots
    assert saved.read_bytes() == chosen


@pytest.mark.asyncio
async def test_the_server_s_own_resume_applies_the_saved_options_and_keeps_them(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Desktop opened a session trusting its project, with a folder
        to read that is gone when the server resumes the session's left turn.
    *Do*: The server alone carries the turn on.
    *Assert*: The turn runs with the saved trust, and the saved options stay
        as the client chose them: the gone folder can come back.
    """
    project = _project(tmp_path_factory)
    shared = tmp_path_factory.mktemp("shared").resolve()
    session_id = await _left_mid_turn_in(
        project,
        {"accessRoots": [str(shared)], "trustWorkspace": True},
        config_dir,
        tmp_path,
        monkeypatch,
        process_services,
    )
    saved = next((tmp_path / "dead").rglob("open_options.json"))
    chosen = saved.read_bytes()
    shared.rmdir()
    calls = _recording_model_calls(monkeypatch)

    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_completed(second, "1", session_id)
    await second.close()

    assert calls[0].temperature == 0.37
    assert saved.read_bytes() == chosen


@pytest.mark.asyncio
async def test_the_server_resumes_a_left_turn_with_no_saved_options_as_before(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: a left turn whose session has no saved options, as one left
    # by an older build.
    project = _project(tmp_path_factory)
    session_id = await _left_mid_turn_in(
        project, {}, config_dir, tmp_path, monkeypatch, process_services
    )
    for saved in (tmp_path / "dead").rglob("open_options.json"):
        saved.unlink()
    calls = _recording_model_calls(monkeypatch)

    # Do
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_completed(second, "1", session_id)
    await second.close()

    # Assert: carried on, in the untrusted project, without its config.
    config = calls[0]
    assert config.temperature != 0.37
    assert config.workspace.roots == (project,)


@pytest.mark.asyncio
async def test_a_chat_opened_while_the_server_resumes_its_turn_attaches_to_it(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server is about to resume alice's left turn.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    gate = asyncio.Event()
    second = _Resuming(process_services, gate)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(second.resuming.wait(), 5)

    # Do: she opens the chat before that resume is answered.
    await _open_resuming(second, "2", DESKTOP)
    opening = asyncio.create_task(
        second.rpc("2", "session/resume", {"sessionId": session_id})
    )
    await asyncio.sleep(0.2)
    gate.set()
    resumed = await asyncio.wait_for(opening, 10)

    # Assert: her chat holds the turn the server carried on.
    read = await second.rpc("1", "session/leftTurns/read", {})
    await second.close()
    assert resumed["state"]["turns"][-1]["status"] == "in_progress"
    assert read["turns"] == []


@pytest.mark.asyncio
async def test_a_chat_opened_while_the_server_stops_its_turn_waits_for_the_stop(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from vibe.app_server import _left_turns

    # Prepare: alice's left turn runs with no client; once the server's own
    # channel has interrupted it, that channel is slow to close.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_running_with_no_client(second, "1")
    closing = asyncio.Event()
    close = _left_turns.AppServerClient.close

    async def slow_close(client: Any) -> None:
        closing.set()
        await asyncio.sleep(0.3)
        await close(client)

    monkeypatch.setattr(_left_turns.AppServerClient, "close", slow_close)
    stopping = asyncio.create_task(second.rpc("1", "session/leftTurns/interrupt", {}))
    await asyncio.wait_for(closing.wait(), 10)

    # Do: she opens the chat while the server's own channel interrupts it.
    chat = _Resuming(process_services)
    await _open_resuming(chat, "1", DESKTOP)
    opened = await asyncio.wait_for(
        chat.rpc("1", "session/resume", {"sessionId": session_id}), 10
    )

    # Assert: the chat opened only once the stop was done.
    stopped_first = stopping.done()
    stopped = await asyncio.wait_for(stopping, 10)
    await chat.close()
    await second.close()
    assert stopped_first
    assert [turn["outcome"] for turn in stopped["turns"]] == ["interrupted"]
    assert opened["state"]["turns"][-1]["status"] == "interrupted"


@pytest.mark.asyncio
async def test_a_left_turn_waits_for_a_process_lifetime_lender(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:

    # Prepare: alice's process-lifetime lender is gone (e.g. refused).
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP, credentials="process")
    process_services.platform_credential_lenders.unregister(
        second_lender(process_services)
    )

    # Do
    for _ in range(250):
        read = await second.rpc("1", "session/leftTurns/read", {})
        if read["status"] != "listing":
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)
    read = await second.rpc("1", "session/leftTurns/read", {})
    await second.close()

    # Assert: it does not run with no sign-in to borrow.
    assert read["turns"] == [{"sessionId": session_id, "state": "waiting_for_lender"}]


@pytest.mark.asyncio
async def test_a_client_that_lends_only_per_chat_is_told_to_declare_a_process_lender(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    sent: list[str] = []

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        sent.append(action.action_id)
        return await _answer_at_once(action, *args, **kwargs)

    _calls, _session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    second = _Resuming(process_services)

    await _open_resuming(second, "1", DESKTOP, credentials="connection")
    await asyncio.sleep(0.3)
    read = await second.rpc("1", "session/leftTurns/read", {})
    await second.close()

    assert read == {"status": "needs_process_lender", "turns": []}
    assert sent == []


@pytest.mark.asyncio
async def test_a_chat_waits_for_the_server_s_resume_then_attaches(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from vibe.app_server import _left_turns

    # Prepare: the server's own resume of alice's left turn is slow. Its
    # deadline scaled down: the old 30 s cap on a chat's wait was a quarter
    # of it.
    monkeypatch.setattr(_left_turns, "RESUME_TIMEOUT_S", 4.0)
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    gate = asyncio.Event()
    second = _Resuming(process_services, gate)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(second.resuming.wait(), 5)
    chat = _Resuming(process_services)
    await _open_resuming(chat, "1", DESKTOP)

    # Do: she opens the chat, and the server's resume ends past that cap.
    opening = asyncio.create_task(
        chat.request("1", "session/resume", {"sessionId": session_id})
    )
    await asyncio.sleep(1.5)
    gate.set()
    answer = await asyncio.wait_for(opening, 10)
    read = await second.rpc("1", "session/leftTurns/read", {})
    await chat.close()
    await second.close()

    # Assert: her chat holds the turn the server carried on.
    assert answer["result"]["state"]["turns"][-1]["status"] == "in_progress", answer
    assert read["turns"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("listing_delay", [0.0, 0.6])
async def test_a_chat_behind_a_server_resume_stuck_past_its_deadline_is_told_busy(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    listing_delay: float,
) -> None:
    from vibe.app_server import _left_turns

    listing = list_on_own_channel

    async def list_before_resume(*args: Any, **kwargs: Any) -> list[str]:
        await asyncio.sleep(listing_delay)
        sessions = await listing(*args, **kwargs)
        # _list uses the same budget: shorten it only once listing has finished.
        monkeypatch.setattr(_left_turns, "RESUME_TIMEOUT_S", 0.5)
        return sessions

    monkeypatch.setitem(globals(), "list_on_own_channel", list_before_resume)

    # Prepare: the server's own resume of alice's left turn hangs, even past
    # its own deadline.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    gate = asyncio.Event()
    second = _Resuming(process_services, gate, stuck=True)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(second.resuming.wait(), 5)
    chat = _Resuming(process_services)
    await _open_resuming(chat, "1", DESKTOP)

    # Do: she opens the chat.
    try:
        answer = await asyncio.wait_for(
            chat.request("1", "session/resume", {"sessionId": session_id}), 10
        )
    finally:
        gate.set()
        await chat.close()
        await second.close()

    # Assert: the session-busy conflict any other holder of the session gets.
    assert answer["error"]["code"] == "conflict"
    assert answer["error"]["data"] == {
        "harnessCode": "session_busy",
        "details": {"session_id": session_id, "process_id": os.getpid()},
    }


@pytest.mark.asyncio
async def test_a_chat_inside_its_checks_when_the_server_stops_its_turn_does_not_take_it(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from vibe.app_server.server import AppServer

    # Prepare: alice's left turn runs with no client; her chat's check is held.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_running_with_no_client(second, "1")
    checking = asyncio.Event()
    release = asyncio.Event()
    check = AppServer._validate_open_callback_capabilities

    async def held_for_the_chat(self: Any, method: str, root: Any = None) -> None:
        if self._left_turn_session is None and not checking.is_set():
            checking.set()
            await release.wait()
        await check(self, method, root)

    monkeypatch.setattr(
        AppServer, "_validate_open_callback_capabilities", held_for_the_chat
    )
    chat = _Resuming(process_services)
    await _open_resuming(chat, "1", DESKTOP)
    opening = asyncio.create_task(
        chat.request("1", "session/resume", {"sessionId": session_id})
    )
    await asyncio.wait_for(checking.wait(), 10)

    # Do: the server stops the turn while the chat is inside its check.
    stopping = asyncio.create_task(second.rpc("1", "session/leftTurns/interrupt", {}))
    async with asyncio.timeout(10):
        while not process_services.open_sessions.resuming(session_id):
            await asyncio.sleep(0.01)
    release.set()
    stopped = await asyncio.wait_for(stopping, 20)
    opened = await asyncio.wait_for(opening, 20)
    await chat.close()
    await second.close()

    # Assert: the stop came first; the chat then holds the turn as it left it.
    assert stopped["turns"][0]["outcome"] == "interrupted", stopped
    assert opened["result"]["state"]["turns"][-1]["status"] == "interrupted"


@pytest.mark.asyncio
async def test_a_server_that_resumes_nothing_tells_an_account_so(
    process_services: ProcessServices,
) -> None:
    from vibe.app_server._runtime import create_harness_server
    from vibe.app_server.client import AppServerClient

    client_side, server_side = memory_transport_pair()
    server = await create_harness_server(
        server_side,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_side, run_peer=server.serve)
    try:
        await client.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "t",
                    "version": "1",
                    "entrypoint": DESKTOP["entrypoint"],
                },
                "account": DESKTOP["account"],
                "capabilities": {"resumeLeftTurns": True},
            },
        )
        await client.notify("initialized", {})
        read = await client.request("session/leftTurns/read", {})
    finally:
        await client.close()

    assert read == {"status": "not_resuming", "turns": []}


class _Process:
    """One app-server process: its services, and a multiplexed server on them."""

    def __init__(self, services: ProcessServices) -> None:
        self.services = services
        self.server = _Resuming(services)

    async def close(self) -> None:
        from vibe.app_server._left_turns import close_left_turns_first

        await self.server.close()
        await close_left_turns_first(
            self.services.left_turns, self.services.open_sessions
        )


def _counting_model_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    held = _local_actions.execute_completion

    async def counting(action: Any, *args: Any, **kwargs: Any) -> Any:
        sent.append(action.action_id)
        return await held(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", counting)
    return sent


async def _until_read(
    processes: list[_Process], channel: str, expected: list[list[str]]
) -> list[Any]:
    reads: list[Any] = []
    for _ in range(150):
        reads = [
            await process.server.rpc(channel, "session/leftTurns/read", {})
            for process in processes
        ]
        if sorted([turn["state"] for turn in read["turns"]] for read in reads) == (
            sorted(expected)
        ):
            return reads
        await asyncio.sleep(0.02)
    raise AssertionError(f"the left turn never read as {expected}: {reads}")


@pytest.mark.asyncio
async def test_two_processes_opting_in_for_one_owner_resume_its_left_turn_once(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from tests.stubs.process_services import fake_process_services

    # Prepare: alice's left turn; two app servers on one store, as Desktop
    # runs several.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    sent = _counting_model_calls(monkeypatch)
    processes = [_Process(process_services), _Process(fake_process_services())]

    try:
        # Do: both opt in for her at once.
        await asyncio.gather(
            *(_open_resuming(process.server, "1", DESKTOP) for process in processes)
        )
        reads = await _until_read(processes, "1", [["running"], []])
        await asyncio.sleep(0.3)
        resumed_once = list(sent)

        # Assert: one resume; the process that runs it alone reports it.
        holder, other = processes if reads[0]["turns"] else processes[::-1]
        assert resumed_once == sent[:1] and len(resumed_once) == 1
        assert (await other.server.rpc("1", "session/leftTurns/read", {}))[
            "turns"
        ] == []

        # Do: the holder exits; the other one's owner opts in again.
        await holder.close()
        await _open_resuming(other.server, "2", DESKTOP)
        await _until_read([other], "2", [["running"]])

        # Assert: it took the left turn over, and resumed it.
        assert len(sent) == 2
        assert (await other.server.rpc("2", "session/leftTurns/read", {}))[
            "status"
        ] == "listed"
    finally:
        for process in processes:
            await process.close()
        await processes[1].services.close()


@pytest.mark.asyncio
async def test_a_process_that_does_not_resume_the_owner_s_turns_stops_none(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from tests.stubs.process_services import fake_process_services

    # Prepare: one process carries alice's left turn on; another opts in after.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    holder = _Process(process_services)
    other = _Process(fake_process_services())
    try:
        await _open_resuming(holder.server, "1", DESKTOP)
        await _until_running_with_no_client(holder.server, "1")
        await _open_resuming(other.server, "1", DESKTOP)
        await _until_read([other], "1", [[]])

        # Do: Desktop stops her left turns on each process.
        elsewhere = await other.server.rpc("1", "session/leftTurns/interrupt", {})
        still = await holder.server.rpc("1", "session/leftTurns/read", {})
        stopped = await holder.server.rpc("1", "session/leftTurns/interrupt", {})

        # Assert: only the process that runs it stops it.
        assert elsewhere["turns"] == []
        assert [turn["state"] for turn in still["turns"]] == ["running"]
        assert stopped["turns"] == [{"sessionId": session_id, "outcome": "interrupted"}]
    finally:
        await holder.close()
        await other.close()
        await other.services.close()


@pytest.mark.asyncio
async def test_a_left_turn_another_process_held_is_resumed_once_it_lets_it_go(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from tests.stubs.process_services import fake_process_services
    from vibe.app_server import _left_turns_claim
    from vibe.app_server._left_turns import close_left_turns_first

    # Prepare: the server is about to resume alice's left turn when a chat in
    # another process opens it, its turn running there.
    monkeypatch.setattr(_left_turns_claim, "_LEASE_POLL_S", 0.05)
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    sent = _counting_model_calls(monkeypatch)
    gate = asyncio.Event()
    holder = _Resuming(process_services, gate)
    chat_services = fake_process_services()
    chat = _Multiplexed(chat_services)
    try:
        await _open_resuming(holder, "1", DESKTOP)
        await asyncio.wait_for(holder.resuming.wait(), 5)
        await chat.open("1", **DESKTOP)
        await chat.rpc("1", "session/resume", {"sessionId": session_id})
        async with asyncio.timeout(5):
            while len(sent) < 1:
                await asyncio.sleep(0.02)
        gate.set()
        await _until_read_as(holder, ["running_elsewhere"])

        # Do: that process exits, its turn still running.
        await chat.close()
        await close_left_turns_first(
            chat_services.left_turns, chat_services.open_sessions
        )
        await _until_read_as(holder, ["running"])

        # Assert: the server resumed it, with one model call of its own.
        assert len(sent) == 2
    finally:
        gate.set()
        await holder.close()
        await chat_services.close()


async def _until_read_as(server: _Multiplexed, states: list[str]) -> None:
    read: Any = None
    for _ in range(150):
        read = await server.rpc("1", "session/leftTurns/read", {})
        if [turn["state"] for turn in read["turns"]] == states:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"the left turn never read as {states}: {read}")


@pytest.mark.asyncio
async def test_a_turn_left_after_the_holder_listed_is_resumed_by_another_process(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from tests.app_server.test_interrupted_session_listing import _answer_then_hold
    from tests.stubs.process_services import fake_process_services
    from vibe.app_server import _left_turns

    # Prepare: alice's first left turn, resumed by one process that keeps it.
    monkeypatch.setattr(_left_turns, "_CLAIM_RETRY_S", 0.05)
    _calls, first_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    holder = _Process(process_services)
    crashed_services = fake_process_services()
    crashed = _Multiplexed(crashed_services)
    later = _Process(fake_process_services())
    try:
        await _open_resuming(holder.server, "1", DESKTOP)
        await _until_running_with_no_client(holder.server, "1")

        # Do: another of her processes dies mid-turn, after that listing; a
        # new process opts in for her.
        calls = _answer_then_hold(monkeypatch)
        calls[0].set()
        await crashed.open("1", **DESKTOP)
        second_id = await crashed.start("1", tmp_path)
        await crashed.turn("1", second_id, "work on it")
        await asyncio.wait_for(calls[1].wait(), timeout=10)
        await crashed.close()
        await crashed_services.close()
        sent = _counting_model_calls(monkeypatch)
        await _open_resuming(later.server, "1", DESKTOP)
        await _until_read([later], "1", [["running"]])
        later_read = await later.server.rpc("1", "session/leftTurns/read", {})
        holder_read = await holder.server.rpc("1", "session/leftTurns/read", {})

        # Assert: the new process resumes the later turn, the first keeps its own.
        assert later_read["turns"] == [{"sessionId": second_id, "state": "running"}]
        assert holder_read["turns"] == [{"sessionId": first_id, "state": "running"}]
        assert len(sent) == 1
    finally:
        await holder.close()
        await later.close()
        await later.services.close()


@pytest.mark.asyncio
async def test_a_left_turn_that_ended_is_not_read_as_running_elsewhere_once_reopened(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from tests.stubs.process_services import fake_process_services

    # Prepare: alice's left turn resumed by one process, to its end; a second
    # process opts in for her too.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    holder = _Process(process_services)
    other = _Process(fake_process_services())
    chat_services = fake_process_services()
    chat = _Multiplexed(chat_services)
    try:
        await _open_resuming(holder.server, "1", DESKTOP)
        await _open_resuming(other.server, "1", DESKTOP)
        await _until_completed(holder.server, "1", session_id)

        # Do: once it stopped there, she just opens that chat in a third one.
        await chat.open("1", **DESKTOP)
        opened: Any = None
        for _ in range(250):
            opened = await chat.request(
                "1", "session/resume", {"sessionId": session_id}
            )
            if "error" not in opened:
                break
            await asyncio.sleep(0.02)
        assert opened is not None and "error" not in opened, opened
        read = await other.server.rpc("1", "session/leftTurns/read", {})

        # Assert: open is not running: no left turn reads as running elsewhere.
        assert read["turns"] == []
    finally:
        await chat.close()
        await chat_services.close()
        await holder.close()
        await other.close()
        await other.services.close()


@pytest.mark.asyncio
async def test_the_server_lists_its_owner_s_left_turns_after_the_opting_in_channel_closed(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from vibe.app_server import _left_turns

    # Prepare: alice's left turn; her opt-in waits behind another process's claim.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    monkeypatch.setattr(_left_turns, "_CLAIM_RETRY_S", 0.05)
    held = asyncio.Event()

    class _HeldOnce:
        def __init__(self, claim: Any) -> None:
            self._claim = claim

        def __getattr__(self, name: str) -> Any:
            return getattr(self._claim, name)

        async def acquire(self) -> bool:
            if not held.is_set():
                held.set()
                return False
            return await self._claim.acquire()

    from vibe.app_server import server as server_module

    claim_type = server_module.LeftTurnsClaim
    monkeypatch.setattr(
        server_module,
        "LeftTurnsClaim",
        lambda *args, **kwargs: _HeldOnce(claim_type(*args, **kwargs)),
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(held.wait(), 5)

    # Do: her channel closes before the claim frees up, and no other opts in.
    await second.client.send({"channelId": "1", "message": None})
    await asyncio.wait_for(second.resuming.wait(), 5)
    chat = _Multiplexed(process_services)
    await chat.open("2", **DESKTOP)
    read = await _until_completed(chat, "2", session_id)
    await chat.close()
    await second.close()

    # Assert: the process listed and carried the turn on all the same.
    assert read["state"]["turns"][-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_a_left_turn_reads_as_resuming_while_the_server_resumes_it(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server's own resume of alice's left turn is open, not done.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    opened = asyncio.Event()
    held = asyncio.Event()

    async def hold(action: Any, *args: Any, **kwargs: Any) -> Any:
        opened.set()
        await held.wait()
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", hold)
    second = _Resuming(process_services)
    try:
        await _open_resuming(second, "1", DESKTOP)
        await asyncio.wait_for(opened.wait(), 10)

        # Do
        read = await second.rpc("1", "session/leftTurns/read", {})

        # Assert: it is the server's own, so it reads as carried on.
        assert [turn["sessionId"] for turn in read["turns"]] == [session_id]
        assert read["turns"][0]["state"] in {"resuming", "running"}
    finally:
        held.set()
        await second.close()


_DELEGATE = "Delegate to a reader"
_ASK = "What did the reader find?"


class _ParentAndHeldReader:
    """The model of a parent that spawns subagent ``reader`` and, if
    ``parent_waits``, waits for it in the same turn.

    The reader's model call holds until ``reader_release`` is set, so an app
    server that stops finds the reader mid-turn; the call sent again holds
    until ``reader_release_again`` is set. A parent request the test does not
    expect is recorded in ``unexpected``.
    """

    def __init__(self, *, parent_waits: bool) -> None:
        self.parent_waits = parent_waits
        self.reader_calls = 0
        self.reader_started = asyncio.Event()
        self.reader_asked_again = asyncio.Event()
        self.reader_answered_again = asyncio.Event()
        self.reader_release = asyncio.Event()
        self.reader_release_again = asyncio.Event()
        self.unexpected: list[str] = []

    async def __call__(
        self, action: Any, messages: Any, *_args: Any, **_kwargs: Any
    ) -> Any:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            self.reader_calls += 1
            again = self.reader_started.is_set()
            if again:
                self.reader_asked_again.set()
            self.reader_started.set()
            await (self.reader_release_again if again else self.reader_release).wait()
            if again:
                self.reader_answered_again.set()
            return model_answer(action, [RustTextContentBlock(text="reader findings")])
        last = messages[-1].model_dump(mode="json")
        said = json.dumps(last)
        if last.get("role") == "user" and _DELEGATE in said:
            spawn = spawn_only("reader", "Read the notes")
            return _call(action, "run_typescript", {"code": spawn})
        if last.get("name") == "run_typescript":
            if self.parent_waits:
                return _call(action, "wait", {"timeout_ms": 60_000})
            return model_answer(action, [RustTextContentBlock(text="done")])
        before = messages[-2].model_dump(mode="json")
        woken = before.get("name") == "wait" and "reader findings" in said
        asked = _ASK in said and "reader findings" in json.dumps([
            message.model_dump(mode="json") for message in messages
        ])
        if last.get("role") == "user" and (woken or asked):
            return model_answer(
                action, [RustTextContentBlock(text="used the reader findings")]
            )
        self.unexpected.append(said)
        return model_answer(action, [RustTextContentBlock(text="unexpected")])


def _call(action: Any, name: str, arguments: dict[str, Any]) -> Any:
    part = RustCompletionResultToolCallPart(
        id=f"{name}-{action.action_id}", name=name, arguments_json=json.dumps(arguments)
    )
    return model_answer(action, [part], finish_reason="tool_call")


async def _until(
    server: _Multiplexed,
    method: str,
    session_id: str,
    done: Callable[[Any], bool],
    what: str,
) -> Any:
    for _ in range(1500):
        read = await server.rpc("1", method, {"sessionId": session_id})
        if done(read):
            return read
        await asyncio.sleep(0.02)
    raise AssertionError(f"{what} never happened")


async def _until_resumed(server: _Multiplexed) -> None:
    for _ in range(1500):
        read = await server.rpc("1", "session/leftTurns/read", {})
        if "resuming" not in [turn["state"] for turn in read["turns"]]:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the server's resume never ended")


def _waiting(read: Any) -> bool:
    return any(
        str(entry.get("toolCallId")).startswith("wait-")
        and entry["state"]["status"] == "running"
        for entry in read["state"]["history"]
    )


def _answered(read: Any) -> bool:
    state = read["state"]
    final = [{"type": "text", "text": "used the reader findings"}]
    idle = state["session"]["status"]["type"] == "idle"
    return idle and state["history"][-1].get("content") == final


def _reader_settled(read: Any) -> bool:
    statuses = [agent["status"] for agent in read["subagents"]]
    return len(statuses) == 1 and statuses != ["running"]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize("stop", ["quit", "crash"])
@pytest.mark.parametrize("parent", ["waiting", "idle"])
async def test_a_subagent_turn_left_mid_flight_is_carried_on_and_reaches_its_parent(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    stop: str,
    parent: str,
) -> None:
    """*Prepare*: Alice's parent session spawned subagent ``reader``, whose
        model call is in flight, and either waits for it with ``wait`` or has
        ended its turn; then her app server quits (its client goes away) or crashes.
    *Do*: Her Desktop connects to a new app server and opts in to left-turn
        resume; the reader's model answers. Only once the server carried the
        reader on does her Desktop open the parent: to read it, and, if the
        parent was idle, to send its next turn.
    *Assert*: The server sent the reader's model call again, once, and the
        reader's turn completed; the parent's model read its answer.
    """
    # Prepare
    model = _ParentAndHeldReader(parent_waits=parent == "waiting")
    monkeypatch.setattr(_local_actions, "execute_completion", model)
    project = build_trusted_project(tmp_path / "project", monkeypatch)
    stores = _pausable_stores(monkeypatch)
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **DESKTOP)
    started = await first.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "approvalPolicy": ApprovalPolicyName.AUTO_APPROVE.value,
                "trustWorkspace": True,
            }
        },
    )
    session_id = started["state"]["session"]["id"]
    await first.turn("1", session_id, _DELEGATE)
    await asyncio.wait_for(model.reader_started.wait(), timeout=30)
    if parent == "idle":
        await _read_once_idle(first, session_id)
    else:
        await _until(first, "session/read", session_id, _waiting, "the parent's wait")
    store = "logs"
    if stop == "crash":
        # As in ``_left_mid_turn_by``: a copy holds no lease, like the store a
        # killed process leaves behind.
        with stores:
            shutil.copytree(tmp_path / "logs", tmp_path / "dead")
        store = "dead"
    await first.close()
    _persist_sessions(config_dir, tmp_path, store)
    model.reader_release.set()

    # Do
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(model.reader_asked_again.wait(), timeout=30)
    await _until_resumed(second)
    model.reader_release_again.set()
    await asyncio.wait_for(model.reader_answered_again.wait(), timeout=30)
    if parent == "waiting":
        await _until(
            second, "session/read", session_id, _answered, "the parent's answer"
        )
    await second.rpc("1", "session/resume", {"sessionId": session_id})
    settled = await _until(
        second, "session/subagents/read", session_id, _reader_settled, "the reader"
    )
    [reader] = settled["subagents"]
    reader_read = await second.rpc(
        "1", "session/read", {"sessionId": reader["sessionId"]}
    )
    if parent == "idle":
        await second.turn("1", session_id, _ASK)
    read = await _until(
        second, "session/read", session_id, _answered, "the parent's answer"
    )
    await second.close()

    # Assert
    assert model.reader_asked_again.is_set()
    assert model.reader_calls == 2
    assert reader["status"] == "idle"
    assert [turn["status"] for turn in reader_read["state"]["turns"]] == ["completed"]
    assert model.unexpected == []
    assert read["state"]["turns"][-1]["status"] == "completed"
    assert read["state"]["history"][-1]["content"] == [
        {"type": "text", "text": "used the reader findings"}
    ]


def _hold_subagent_finish(
    monkeypatch: pytest.MonkeyPatch, parent_id: str, *, release_after_read: bool
) -> tuple[asyncio.Event, asyncio.Event]:
    held, release = asyncio.Event(), asyncio.Event()
    read_stream = LocalSessionApiTransport.read_stream
    read_with_extensions = LocalSessionApiTransport.read_with_extensions

    async def hold_finish(
        transport: LocalSessionApiTransport, params: EventsReadParams
    ) -> AsyncGenerator[StreamBatch]:
        stream = cast(AsyncGenerator[StreamBatch], read_stream(transport, params))
        async with aclosing(stream) as batches:
            async for batch in batches:
                if (
                    transport.session_id == parent_id
                    and params.session_id != parent_id
                    and any(
                        isinstance(item, Event)
                        and isinstance(item.payload, TurnTerminatedEvent)
                        for item in batch.events
                    )
                ):
                    held.set()
                    await release.wait()
                yield batch

    async def read_child(
        transport: LocalSessionApiTransport, params: ApiSessionReadParams
    ) -> tuple[ApiSessionReadResponse, VibeSessionReadResponse]:
        child_read = (
            transport.session_id == parent_id and params.session_id != parent_id
        )
        reply = await read_with_extensions(transport, params)
        if child_read and held.is_set() and release_after_read:
            release.set()
        return reply

    monkeypatch.setattr(LocalSessionApiTransport, "read_stream", hold_finish)
    monkeypatch.setattr(LocalSessionApiTransport, "read_with_extensions", read_child)
    return held, release


@asynccontextmanager
async def _subagent_with_unpublished_finish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    release_after_read: bool,
) -> AsyncGenerator[tuple[AppServerClient, dict[str, str], dict[str, str], Any]]:
    model = _ParentAndHeldReader(parent_waits=False)
    monkeypatch.setattr(_local_actions, "execute_completion", model)
    project = build_trusted_project(tmp_path / "project", monkeypatch)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        await client.request(
            "initialize",
            {
                "clientInfo": {"name": "test", "version": "1", "entrypoint": "desktop"},
                "account": DESKTOP["account"],
            },
        )
        await client.notify("initialized")
        started = await client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(project),
                    "approvalPolicy": ApprovalPolicyName.AUTO_APPROVE.value,
                    "trustWorkspace": True,
                }
            },
        )
        parent = {"sessionId": started["state"]["session"]["id"]}
        held, release = _hold_subagent_finish(
            monkeypatch, parent["sessionId"], release_after_read=release_after_read
        )
        try:
            await client.request(
                "turn/start",
                {**parent, "message": [{"type": "text", "text": _DELEGATE}]},
            )
            await asyncio.wait_for(model.reader_started.wait(), timeout=5)
            async with asyncio.timeout(5):
                while (await client.request("session/read", parent))["state"][
                    "session"
                ]["status"]["type"] != "idle":
                    await asyncio.sleep(0.02)
            [reader] = (await client.request("session/subagents/read", parent))[
                "subagents"
            ]
            child = {"sessionId": reader["sessionId"]}
            published = await client.request("session/read", child)
            assert [turn["status"] for turn in published["state"]["turns"]] == [
                "in_progress"
            ]

            model.reader_release.set()
            await asyncio.wait_for(held.wait(), timeout=5)
            [reader] = (await client.request("session/subagents/read", parent))[
                "subagents"
            ]
            assert reader["status"] == "idle"
            yield client, parent, child, published
        finally:
            release.set()
            model.reader_release.set()
    finally:
        await client.close()


def _assert_published_conversation(conversation: Any, published: Any) -> None:
    assert conversation["state"]["turns"] == published["state"]["turns"]
    assert conversation["lastEventId"] == published["lastEventId"]
    assert conversation["lastEventId"] == conversation["state"]["eventId"]


@pytest.mark.asyncio
async def test_subagent_read_returns_the_completed_turn_after_catch_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    async with _subagent_with_unpublished_finish(
        tmp_path, monkeypatch, process_services, release_after_read=True
    ) as (client, _, child, _):
        async with asyncio.timeout(3):
            conversation = await client.request("session/read", child)

    state = conversation["state"]
    assert [turn["status"] for turn in state["turns"]] == ["completed"]
    assert conversation["lastEventId"] == state["eventId"]


@pytest.mark.asyncio
async def test_subagent_read_returns_the_published_turn_when_catch_up_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setattr(_session_api_path, "_DRAIN_TIMEOUT_SECONDS", 0.1)
    async with _subagent_with_unpublished_finish(
        tmp_path, monkeypatch, process_services, release_after_read=False
    ) as (client, _, child, published):
        async with asyncio.timeout(3):
            conversation = await client.request("session/read", child)

    _assert_published_conversation(conversation, published)


@pytest.mark.asyncio
async def test_subagent_read_returns_the_published_turn_during_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    summarizing, finish_summary = asyncio.Event(), asyncio.Event()
    async with _subagent_with_unpublished_finish(
        tmp_path, monkeypatch, process_services, release_after_read=False
    ) as (client, parent, child, published):
        complete = _local_actions.execute_completion

        async def pause_summary(
            action: RustLLMCallAction, *args: Any, **kwargs: Any
        ) -> Any:
            if action.trigger != "manual":
                return await complete(action, *args, **kwargs)
            summarizing.set()
            await finish_summary.wait()
            return model_answer(
                action, [RustTextContentBlock(text="<summary>Done</summary>")]
            )

        monkeypatch.setattr(_local_actions, "execute_completion", pause_summary)
        compact = asyncio.create_task(client.request("session/compact", parent))
        try:
            await asyncio.wait_for(summarizing.wait(), timeout=5)
            async with asyncio.timeout(3):
                conversation = await client.request("session/read", child)
            assert not compact.done()
        finally:
            finish_summary.set()
            await asyncio.wait_for(compact, timeout=5)

    _assert_published_conversation(conversation, published)


@pytest.mark.asyncio
async def test_a_fork_of_a_closed_session_keeps_the_options_it_was_opened_with(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: a session Desktop opened with another root, closed after a turn.
    project = _project(tmp_path_factory)
    extra = tmp_path_factory.mktemp("extra-root").resolve()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {"agentConfig": {"cwd": str(project), "workspaceRoots": [str(extra)]}},
    )
    source_id = started["state"]["session"]["id"]
    await server.turn("1", source_id, "work on it")
    await server.rpc("1", "session/stop", {"sessionId": source_id})

    # Do: fork it, naming nothing, and run a turn in the fork.
    await server.open("2", **DESKTOP)
    forked = await server.rpc("2", "session/fork", {"sourceSessionId": source_id})
    fork_id = forked["state"]["session"]["id"]
    await server.turn("2", fork_id, "and on")
    await server.close()

    # Assert: the fork keeps the source's folder for its own server resume.
    assert _saved_roots(tmp_path / "logs" / "unified" / fork_id) == [str(extra)]


@pytest.mark.asyncio
async def test_a_fork_keeps_a_folder_missing_when_it_forks(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop opened with another root, closed after a
        turn; that root is then gone for a while.
    *Do*: Fork it, naming nothing, and run a turn in the fork.
    *Assert*: The fork's saved options keep the folder as the client chose it.
    """
    project = _project(tmp_path_factory)
    extra = tmp_path_factory.mktemp("extra-root").resolve()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {"agentConfig": {"cwd": str(project), "workspaceRoots": [str(extra)]}},
    )
    source_id = started["state"]["session"]["id"]
    await server.turn("1", source_id, "work on it")
    await server.rpc("1", "session/stop", {"sessionId": source_id})
    extra.rmdir()

    await server.open("2", **DESKTOP)
    forked = await server.rpc("2", "session/fork", {"sourceSessionId": source_id})
    fork_id = forked["state"]["session"]["id"]
    await server.turn("2", fork_id, "and on")
    await server.close()

    assert _saved_roots(tmp_path / "logs" / "unified" / fork_id) == [str(extra)]


@pytest.mark.asyncio
async def test_a_fork_in_place_keeps_a_folder_around_its_source_s_project(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop opened in a project, naming the folder
        that holds it too, then closed.
    *Do*: Fork it where it runs, naming nothing.
    *Assert*: The fork keeps that folder: only a fork that leaves for a
        worktree drops folders around the checkout it leaves.
    """
    project = _project(tmp_path_factory)
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "workspaceRoots": [str(project), str(project.parent)],
            }
        },
    )
    source_id = started["state"]["session"]["id"]
    await server.turn("1", source_id, "work on it")
    await server.rpc("1", "session/stop", {"sessionId": source_id})

    await server.open("2", **DESKTOP)
    forked = await server.rpc("2", "session/fork", {"sourceSessionId": source_id})
    fork_id = forked["state"]["session"]["id"]
    await server.turn("2", fork_id, "and on")
    await server.close()

    assert _saved_roots(tmp_path / "logs" / "unified" / fork_id) == [
        str(project.parent)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/fork", "session/rewind"])
async def test_a_fork_of_a_live_source_keeps_the_source_s_saved_options(
    method: str,
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session an older Desktop opened trusting its project,
        with instructions and its shared attachments folder beside the
        session's own folder inside it, then closed; another channel, which
        withdraws the shared folder, resumes it naming nothing, so it runs
        live without options of its own.
    *Do*: Fork it from there, plainly or by a rewind, and run a turn in the
        fork.
    *Assert*: The fork saved its source's options, without the shared folder.
    """
    project = _project(tmp_path_factory)
    shared = tmp_path_factory.mktemp("code-attachments").resolve()
    own = shared / "session-a"
    own.mkdir()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "trustWorkspace": True,
                "instructions": "Answer briefly.",
                "workspaceRoots": [str(shared), str(own)],
            }
        },
    )
    source_id = started["state"]["session"]["id"]
    for message_id in ("first", "second"):
        await server.rpc(
            "1",
            "turn/start",
            {
                "sessionId": source_id,
                "clientUserMessageId": message_id,
                "message": [{"type": "text", "text": message_id}],
            },
        )
        await _until_completed(server, "1", source_id)
    await server.rpc("1", "session/stop", {"sessionId": source_id})
    await _open_resuming(
        server, "2", DESKTOP, client_tools={"withdrawnRoots": [str(shared)]}
    )
    await server.rpc("2", "session/resume", {"sessionId": source_id})

    forked = await server.rpc(
        "2",
        method,
        {"sourceSessionId": source_id}
        if method == "session/fork"
        else {"sessionId": source_id, "entryId": "second"},
    )
    fork_id = forked["state"]["session"]["id"]
    await server.turn("2", fork_id, "go on")
    await _until_completed(server, "2", fork_id)
    await server.close()

    saved = json.loads(
        (tmp_path / "logs" / "unified" / fork_id / "open_options.json").read_text()
    )
    assert fork_id != source_id
    assert saved["options"]["trust_workspace"] is True
    assert saved["options"]["instructions"] == "Answer briefly."
    assert str(own) in saved["options"]["workspace_roots"]
    assert str(shared) not in saved["options"]["workspace_roots"]


@pytest.mark.asyncio
async def test_a_fork_of_a_source_never_stored_keeps_the_source_s_options(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop started trusting its project, with
        instructions, before any turn stores it.
    *Do*: Fork it and run a turn in the fork.
    *Assert*: The fork saved its source's options.
    """
    project = _project(tmp_path_factory)
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "trustWorkspace": True,
                "instructions": "Answer briefly.",
            }
        },
    )
    source_id = started["state"]["session"]["id"]
    source_dir = tmp_path / "logs" / "unified" / source_id
    stored_before_fork = (source_dir / "CURRENT").exists()

    forked = await server.rpc("1", "session/fork", {"sourceSessionId": source_id})
    fork_id = forked["state"]["session"]["id"]
    await server.turn("1", fork_id, "go on")
    await _until_completed(server, "1", fork_id)
    await server.close()

    saved = json.loads(
        (tmp_path / "logs" / "unified" / fork_id / "open_options.json").read_text()
    )
    assert not stored_before_fork
    assert saved["options"]["trust_workspace"] is True
    assert saved["options"]["instructions"] == "Answer briefly."


@pytest.mark.asyncio
async def test_a_full_open_with_fewer_folders_narrows_the_session(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop opened with a folder beside its project,
        then closed.
    *Do*: Reopen it naming only the project, as an editor does once its user
        removed that folder, and run a turn.
    *Assert*: The turn runs without the folder, and the saved options no
        longer name it, so the server's own resume will not bring it back.
    """
    project = _project(tmp_path_factory)
    extra = tmp_path_factory.mktemp("extra-root").resolve()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "workspaceRoots": [str(project), str(extra)],
            }
        },
    )
    session_id = started["state"]["session"]["id"]
    await server.turn("1", session_id, "work on it")
    await _until_completed(server, "1", session_id)
    await server.rpc("1", "session/stop", {"sessionId": session_id})
    calls = _recording_model_calls(monkeypatch)

    await server.open("2", **DESKTOP)
    await server.rpc(
        "2",
        "session/resume",
        {
            "sessionId": session_id,
            "agentConfig": {"cwd": str(project), "workspaceRoots": [str(project)]},
        },
    )
    await server.turn("2", session_id, "and on")
    await _until_completed(server, "2", session_id)
    await server.close()

    assert extra not in calls[-1].workspace.roots
    assert _saved_roots(tmp_path / "logs" / "unified" / session_id) == []


@pytest.mark.asyncio
async def test_a_reopen_that_withholds_trust_takes_back_the_saved_trust(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop opened trusting its project, then closed.
    *Do*: Reopen it with an explicit ``trustWorkspace: false`` and close,
        without a turn.
    *Assert*: The saved options no longer trust the project as soon as the
        owner reopened it, so the server's own resume will not either.
    """
    project = _project(tmp_path_factory)
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {"agentConfig": {"cwd": str(project), "trustWorkspace": True}},
    )
    session_id = started["state"]["session"]["id"]
    await server.turn("1", session_id, "work on it")
    await server.rpc("1", "session/stop", {"sessionId": session_id})

    await server.open("2", **DESKTOP)
    await server.rpc(
        "2",
        "session/resume",
        {
            "sessionId": session_id,
            "agentConfig": {"cwd": str(project), "trustWorkspace": False},
        },
    )
    await server.close()

    saved = json.loads(
        (tmp_path / "logs" / "unified" / session_id / "open_options.json").read_text()
    )
    assert saved["options"]["trust_workspace"] is False


@pytest.mark.asyncio
async def test_attaching_to_a_resumed_turn_with_a_cwd_keeps_the_saved_open_options(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop opened trusting its project with an extra
        folder, whose left turn the server resumed and holds running.
    *Do*: A client attaches naming ``cwd`` and an attachments folder, without
        restating ``trustWorkspace`` or the original folder, and enqueues a
        follow-up turn.
    *Assert*: The saved ``open_options.json`` keeps the original trust and
        extra folder: attaching to a running session never replaces them.
    """
    project = _project(tmp_path_factory)
    extra = tmp_path_factory.mktemp("extra-root").resolve()
    attachments = tmp_path_factory.mktemp("attachments").resolve()
    session_id = await _left_mid_turn_in(
        project,
        {"workspaceRoots": [str(project), str(extra)], "trustWorkspace": True},
        config_dir,
        tmp_path,
        monkeypatch,
        process_services,
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_running_with_no_client(second, "1")

    await _open_resuming(second, "2", DESKTOP)
    await second.rpc(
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
    await second.rpc(
        "2",
        "session/turn/enqueue",
        {
            "sessionId": session_id,
            "entries": [
                {"role": "user", "content": [{"type": "text", "text": "next"}]}
            ],
        },
    )
    await second.close()

    saved = json.loads(
        (tmp_path / "dead" / "unified" / session_id / "open_options.json").read_text()
    )
    assert saved["options"]["trust_workspace"] is True
    assert saved["options"]["workspace_roots"] == [str(extra)]


@pytest.mark.asyncio
async def test_attaching_from_another_entrypoint_keeps_the_opener_s_saved_open_options(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop opened trusting its project with an extra
        folder, parked mid-turn after its channel closed.
    *Do*: A CLI channel on the same account attaches and enqueues a turn,
        then forks the session.
    *Assert*: ``open_options.json`` still belongs to Desktop, and the CLI's
        fork does not inherit Desktop's options.
    """
    project = _project(tmp_path_factory)
    extra = tmp_path_factory.mktemp("extra-root").resolve()
    calls = _answer_then_hold(monkeypatch)
    calls[0].set()
    _persist_sessions(config_dir, tmp_path)
    server = _Resuming(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "workspaceRoots": [str(project), str(extra)],
                "trustWorkspace": True,
            }
        },
    )
    session_id = started["state"]["session"]["id"]
    await server.turn("1", session_id, "work on it")
    await asyncio.wait_for(calls[1].wait(), timeout=10)
    await server.client.send({"channelId": "1", "message": None})
    async with asyncio.timeout(5):
        while process_services.open_sessions.parked(session_id) is None:
            await asyncio.sleep(0.02)

    cli = {**DESKTOP, "entrypoint": "cli"}
    await server.open("2", **cli)
    await server.rpc("2", "session/resume", {"sessionId": session_id})
    await server.rpc(
        "2",
        "session/turn/enqueue",
        {
            "sessionId": session_id,
            "entries": [
                {"role": "user", "content": [{"type": "text", "text": "next"}]}
            ],
        },
    )
    forked = await server.rpc("2", "session/fork", {"sourceSessionId": session_id})
    fork_id = forked["state"]["session"]["id"]
    await server.close()

    saved = json.loads(
        (tmp_path / "logs" / "unified" / session_id / "open_options.json").read_text()
    )
    assert saved["owner"]["entrypoint"] == "desktop"
    assert saved["options"]["trust_workspace"] is True
    assert not (tmp_path / "logs" / "unified" / fork_id / "open_options.json").exists()


@pytest.mark.asyncio
async def test_a_fork_naming_nothing_opens_with_its_source_s_saved_open_options(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop opened trusting its project, with a system
        prompt, a disabled tool, an access root, and an extra folder; closed
        after a turn, session trust cleared.
    *Do*: Fork it naming nothing and run a turn in the fork right away.
    *Assert*: That live turn already runs with the project's trusted config
        and the source's system prompt, disabled tool, access root, and extra
        folder.
    """
    project = _project(tmp_path_factory)
    extra = tmp_path_factory.mktemp("extra-root").resolve()
    shared = tmp_path_factory.mktemp("shared-docs").resolve()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "workspaceRoots": [str(project), str(extra)],
                "accessRoots": [str(shared)],
                "trustWorkspace": True,
                "systemPrompt": "CUSTOM FORK PROMPT",
                "disabledTools": ["todo"],
            }
        },
    )
    source_id = started["state"]["session"]["id"]
    await server.turn("1", source_id, "work on it")
    await server.rpc("1", "session/stop", {"sessionId": source_id})
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])

    seen: list[tuple[Any, Any, Any]] = []

    async def capture(
        action: Any, messages: Any, tools: Any, config: Any, **_: Any
    ) -> Any:
        seen.append((config, messages, tools))
        return await _answer_at_once(action)

    monkeypatch.setattr(_local_actions, "execute_completion", capture)
    await server.open("2", **DESKTOP)
    forked = await server.rpc("2", "session/fork", {"sourceSessionId": source_id})
    fork_id = forked["state"]["session"]["id"]
    await server.turn("2", fork_id, "continue")
    await _until_completed(server, "2", fork_id)
    await server.close()

    assert seen
    config, messages, tools = seen[-1]
    assert config.temperature == 0.37
    assert extra in config.workspace.roots
    assert shared in config.workspace.roots
    system = "\n".join(str(m.content) for m in messages if m.role == "system")
    assert "CUSTOM FORK PROMPT" in system
    assert all(tool.name != "todo" for tool in tools)


@pytest.mark.asyncio
async def test_a_fork_naming_nothing_leaves_out_the_folders_its_client_withdrew(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: An older Desktop opened a session with its shared
        attachments folder, which holds every session's attachments, beside
        the session's own folder inside it; closed after a turn.
    *Do*: A client withdrawing the shared folder forks it naming nothing, and
        runs a turn in the fork.
    *Assert*: The fork runs with the source's own folder but not the shared
        one, and its own saved options leave the shared one out. A fork
        naming nothing continues its source's conversation, so it keeps the
        source's own folder (Desktop names its forks' roots).
    """
    project = _project(tmp_path_factory)
    shared = tmp_path_factory.mktemp("code-attachments").resolve()
    own = shared / "session-a"
    own.mkdir()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project),
                "workspaceRoots": [str(project), str(shared), str(own)],
            }
        },
    )
    source_id = started["state"]["session"]["id"]
    await server.turn("1", source_id, "work on it")
    await server.rpc("1", "session/stop", {"sessionId": source_id})
    calls = _recording_model_calls(monkeypatch)

    await _open_resuming(
        server, "2", DESKTOP, client_tools={"withdrawnRoots": [str(shared)]}
    )
    forked = await server.rpc("2", "session/fork", {"sourceSessionId": source_id})
    fork_id = forked["state"]["session"]["id"]
    await server.turn("2", fork_id, "continue")
    await _until_completed(server, "2", fork_id)
    await server.close()

    roots = calls[-1].workspace.roots
    assert own in roots
    assert shared not in roots
    record = next(
        path
        for path in tmp_path.rglob("open_options.json")
        if path.parent.name == fork_id
    )
    saved_roots = json.loads(record.read_bytes())["options"]["workspace_roots"]
    assert str(own) in saved_roots
    assert str(shared) not in saved_roots


@pytest.mark.asyncio
async def test_a_fork_without_cwd_checks_explicit_kept_fields_through_admissible_options(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop opened in a project that was later
        explicitly untrusted, closed after a turn.
    *Do*: Fork it without a ``cwd``, explicitly sending ``trustWorkspace: true``
        and a missing folder in ``workspaceRoots``.
    *Assert*: The fork's open drops the missing folder and refuses trust on the
        untrusted project instead of overwriting the sanitized options.
    """
    project = _project(tmp_path_factory)
    missing = tmp_path_factory.mktemp("gone").resolve()
    missing.rmdir()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {"agentConfig": {"cwd": str(project), "trustWorkspace": True}},
    )
    source_id = started["state"]["session"]["id"]
    await server.turn("1", source_id, "work on it")
    await server.rpc("1", "session/stop", {"sessionId": source_id})
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])
    trusted_folders_manager.add_untrusted(project)

    calls = _recording_model_calls(monkeypatch)
    await server.open("2", **DESKTOP)
    forked = await server.rpc(
        "2",
        "session/fork",
        {
            "sourceSessionId": source_id,
            "agentConfig": {"trustWorkspace": True, "workspaceRoots": [str(missing)]},
        },
    )
    fork_id = forked["state"]["session"]["id"]
    await server.turn("2", fork_id, "continue")
    await _until_completed(server, "2", fork_id)
    await server.close()

    assert calls
    assert calls[-1].temperature != 0.37
    assert missing not in calls[-1].workspace.roots


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_worktree_session_reopened_never_gets_its_checkout_back(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop started in a worktree of a repository,
        then closed.
    *Do*: Reopen it naming the repository's folder and the folder that
        holds it, and run a turn.
    *Assert*: The turn runs in the worktree without either folder.
    """
    repo = _repository(tmp_path_factory)
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(repo),
                "worktree": {"kind": "create", "name": "wt", "branch": "vibe/wt"},
            }
        },
    )
    session_id = started["state"]["session"]["id"]
    await server.turn("1", session_id, "work on it")
    await _until_completed(server, "1", session_id)
    await server.rpc("1", "session/stop", {"sessionId": session_id})
    calls = _recording_model_calls(monkeypatch)

    await server.open("2", **DESKTOP)
    await server.rpc(
        "2",
        "session/resume",
        {
            "sessionId": session_id,
            "agentConfig": {
                "cwd": str(repo),
                "workspaceRoots": [str(repo), str(repo.parent)],
            },
        },
    )
    await server.turn("2", session_id, "and on")
    await _until_completed(server, "2", session_id)
    await server.close()

    roots = calls[-1].workspace.roots
    assert calls[-1].workspace.cwd != repo
    assert repo not in roots
    assert repo.parent not in roots


def _saved_roots(session_dir: Path) -> list[str]:
    saved = json.loads((session_dir / "open_options.json").read_text())
    return saved["options"]["workspace_roots"]


def _stored_metadata(session_dir: Path) -> dict[str, Any]:
    from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore

    stored = UnifiedSessionStore(session_dir.parent.parent, session_dir.name).load()
    return stored.runtime_state.session_metadata.model_dump()


def _repository(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from git import Repo

    repo_root = _project(tmp_path_factory)
    repo = Repo.init(repo_root, initial_branch="main")
    with repo.config_writer() as git_config:
        git_config.set_value("user", "name", "Tester")
        git_config.set_value("user", "email", "t@example.com")
        git_config.set_value("commit", "gpgsign", "false")
    repo.index.add([".vibe/config.toml"])
    repo.index.commit("initial")
    return repo_root


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_worktree_fork_keeps_its_source_s_open_options(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Desktop opened a session in a worktree of an untrusted repo,
        trusting it, with another root and instructions, then closed it.
    *Do*: Fork it, naming nothing: the fork moves into a worktree of its own;
        run a turn there; then read its saved options as a restart does.
    *Assert*: The fork saved its source's trust, extra root and instructions,
        not the checkout the source was started from, and a restart loads
        them, still trusted, for the fork's own folder.
    """
    repo = _repository(tmp_path_factory)
    extra = tmp_path_factory.mktemp("extra-root").resolve()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(repo),
                "workspaceRoots": [str(repo), str(extra)],
                "trustWorkspace": True,
                "instructions": "Answer briefly.",
                "worktree": {
                    "kind": "create",
                    "name": "source",
                    "branch": "vibe/source",
                },
            }
        },
    )
    source_id = started["state"]["session"]["id"]
    await server.turn("1", source_id, "work on it")
    await _until_completed(server, "1", source_id)
    await server.rpc("1", "session/stop", {"sessionId": source_id})

    await server.open("2", **DESKTOP)
    forked = await server.rpc("2", "session/fork", {"sourceSessionId": source_id})
    fork_id = forked["state"]["session"]["id"]
    fork_cwd = Path(forked["state"]["session"]["cwd"])
    await server.turn("2", fork_id, "and on")
    await _until_completed(server, "2", fork_id)
    await server.close()
    fork_dir = tmp_path / "logs" / "unified" / fork_id
    saved = json.loads((fork_dir / "open_options.json").read_text())
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])
    loaded = load_open_options(
        fork_dir, saved["owner"], fork_cwd, trusted_folders_manager
    )

    assert fork_cwd != repo
    assert saved["options"]["workspace_roots"] == [str(extra)]
    assert saved["options"]["trust_workspace"] is True
    assert saved["options"]["instructions"] == "Answer briefly."
    assert loaded is not None
    assert loaded.trust_workspace
    assert loaded.workspace_roots == [str(extra)]


@pytest.mark.asyncio
async def test_relocating_to_an_unseen_folder_drops_saved_trust_on_server_resume(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Desktop opens a trusted session in project A with an access
        root and an extra folder, relocates it to unseen project B, and its
        turn is left mid-flight when the app server dies.
    *Do*: The server alone resumes the left turn in project B.
    *Assert*: Project B does not receive project A's trust or access roots,
        while the extra workspace root stays.
    """
    project_a = _project(tmp_path_factory)
    project_b = tmp_path_factory.mktemp("project-b").resolve()
    (project_b / ".vibe").mkdir()
    (project_b / ".vibe" / "config.toml").write_text(
        '[[models]]\nname = "mistral-vibe-cli-latest"\nprovider = "mistral"\n'
        'alias = "devstral-latest"\ntemperature = 0.23\n'
    )
    extra = tmp_path_factory.mktemp("extra-root").resolve()
    shared = tmp_path_factory.mktemp("shared-docs").resolve()
    calls = _answer_then_hold(monkeypatch)
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **DESKTOP)
    started = await first.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project_a),
                "workspaceRoots": [str(project_a), str(extra)],
                "accessRoots": [str(shared)],
                "trustWorkspace": True,
            }
        },
    )
    session_id = started["state"]["session"]["id"]
    await first.turn("1", session_id, "start in A")
    await _until_completed(first, "1", session_id)
    await first.rpc(
        "1", "session/relocate", {"sessionId": session_id, "cwd": str(project_b)}
    )
    await first.turn("1", session_id, "work in B")
    await asyncio.wait_for(calls[1].wait(), timeout=10)
    shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    await first.close()
    _persist_sessions(config_dir, tmp_path, "dead")
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])

    recorded = _recording_model_calls(monkeypatch)
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_completed(second, "1", session_id)
    await second.close()

    assert recorded
    assert recorded[-1].temperature != 0.23
    assert shared not in recorded[-1].workspace.roots
    assert extra in recorded[-1].workspace.roots


@pytest.mark.asyncio
async def test_relocating_to_an_unseen_folder_drops_saved_trust_on_cwd_less_fork(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Desktop opens a trusted session in project A with an access
        root, relocates it to unseen project B, and stops it.
    *Do*: Desktop forks it naming nothing and runs a turn in the fork.
    *Assert*: The fork in project B does not receive project A's trust or
        access roots.
    """
    project_a = _project(tmp_path_factory)
    project_b = tmp_path_factory.mktemp("project-b").resolve()
    (project_b / ".vibe").mkdir()
    (project_b / ".vibe" / "config.toml").write_text(
        '[[models]]\nname = "mistral-vibe-cli-latest"\nprovider = "mistral"\n'
        'alias = "devstral-latest"\ntemperature = 0.23\n'
    )
    shared = tmp_path_factory.mktemp("shared-docs").resolve()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project_a),
                "accessRoots": [str(shared)],
                "trustWorkspace": True,
            }
        },
    )
    source_id = started["state"]["session"]["id"]
    await server.turn("1", source_id, "start in A")
    await _until_completed(server, "1", source_id)
    await server.rpc(
        "1", "session/relocate", {"sessionId": source_id, "cwd": str(project_b)}
    )
    await server.rpc("1", "session/stop", {"sessionId": source_id})
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])

    recorded = _recording_model_calls(monkeypatch)
    await server.open("2", **DESKTOP)
    forked = await server.rpc("2", "session/fork", {"sourceSessionId": source_id})
    fork_id = forked["state"]["session"]["id"]
    await server.turn("2", fork_id, "work in B")
    await _until_completed(server, "2", fork_id)
    await server.close()

    assert recorded
    assert recorded[-1].temperature != 0.23
    assert shared not in recorded[-1].workspace.roots


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_entering_a_managed_worktree_keeps_saved_trust_on_server_resume(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Desktop opens a trusted session in a git repository, moves
        it into a managed worktree of that repo, and its turn is left
        mid-flight when the app server dies.
    *Do*: The server alone resumes the left turn in the worktree.
    *Assert*: The resumed turn in the worktree still runs with the repo's
        trusted config.
    """
    from git import Repo

    from tests.stubs.process_services import fake_process_services
    from vibe.app_server._enter_worktree import EnterWorktreeArgs

    repo_root = _repository(tmp_path_factory)
    (repo_root / ".vibe").mkdir(exist_ok=True)
    (repo_root / ".vibe" / "config.toml").write_text(
        '[[models]]\nname = "mistral-vibe-cli-latest"\nprovider = "mistral"\n'
        'alias = "devstral-latest"\ntemperature = 0.37\n'
    )
    git_repo = Repo(repo_root)
    git_repo.index.add([".vibe/config.toml"])
    git_repo.index.commit("add project config")
    git_repo.close()

    calls = _answer_then_hold(monkeypatch)
    _persist_sessions(config_dir, tmp_path)
    first_services = fake_process_services()
    first = _Resuming(first_services)
    await first.open("1", **DESKTOP)
    started = await first.rpc(
        "1",
        "session/start",
        {"agentConfig": {"cwd": str(repo_root), "trustWorkspace": True}},
    )
    session_id = started["state"]["session"]["id"]
    await first.turn("1", session_id, "start in repo")
    await _until_completed(first, "1", session_id)
    backend: Any = first.servers[0]._server._root

    async def announce(_sid: str, _cwd: str) -> None:
        return None

    await backend.enter_worktree(
        EnterWorktreeArgs(name="wt-trust"), announce_cwd=announce
    )
    await backend._session._settle_workspace_move()
    assert Path(backend.cwd) != repo_root

    await first.turn("1", session_id, "work in worktree")
    await asyncio.wait_for(calls[1].wait(), timeout=10)
    shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    await first.close()
    await first_services.close()
    _persist_sessions(config_dir, tmp_path, "dead")
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])

    recorded = _recording_model_calls(monkeypatch)
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_completed(second, "1", session_id)
    await second.close()

    assert recorded
    assert recorded[-1].temperature == 0.37


@pytest.mark.asyncio
async def test_session_list_and_read_report_running_during_startup_grace_and_reopen(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A turn alice's app server left mid-flight, with a long
        startup grace (Window A) and a gated reopen (Window B).
    *Do*: Alice lists and reads the session during startup grace, then again
        while LeftTurns is mid-reopen; bob also reads it.
    *Assert*: Alice sees status ``running`` (never settled to idle) during
        both windows, while bob still sees ``idle``.
    """
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _hold_in_startup_grace(monkeypatch)
    gate = asyncio.Event()
    second = _Resuming(process_services, gate=gate)
    await _open_resuming(second, "1", DESKTOP)
    await second.open("2", **OTHER_USER)

    # Window A: during startup grace, before LeftTurns has listed.
    listed_a = await second.rpc("1", "session/list", {"limit": 20})
    item_a = next(i for i in listed_a["items"] if i["id"] == session_id)
    read_a = await second.rpc("1", "session/read", {"sessionId": session_id})
    other_read = await second.rpc("2", "session/read", {"sessionId": session_id})
    assert not second.listing.is_set()
    assert not second.resuming.is_set()

    # Window B: release startup grace so LeftTurns lists and blocks mid-reopen.
    await second.close()
    await process_services.left_turns.close()
    monkeypatch.setattr(_left_turns, "STARTUP_GRACE_S", 0.0)

    from tests.stubs.process_services import fake_process_services

    third_services = fake_process_services()
    third = _Resuming(third_services, gate=gate)
    await _open_resuming(third, "1", DESKTOP)
    await third.rpc("1", "session/list", {"limit": 20})
    await asyncio.wait_for(third.resuming.wait(), timeout=10)
    listed_b = await third.rpc("1", "session/list", {"limit": 20})
    item_b = next(i for i in listed_b["items"] if i["id"] == session_id)
    read_b = await third.rpc("1", "session/read", {"sessionId": session_id})

    gate.set()
    await _until_completed(third, "1", session_id)
    await third.close()
    await third_services.close()

    assert item_a["status"]["type"] == "running"
    assert read_a["state"]["session"]["status"]["type"] == "running"
    assert other_read["state"]["session"]["status"]["type"] == "idle"
    assert item_b["status"]["type"] == "running"
    assert read_b["state"]["session"]["status"]["type"] == "running"


@pytest.mark.asyncio
async def test_interrupting_left_turns_notifies_session_states_changed_and_settles_to_idle(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A left turn waiting in startup grace, with a channel
        listening to ``session/states/changed``.
    *Do*: List once (the channel's first listing starts startup grace), read
        it during grace (running), then interrupt left turns.
    *Assert*: ``session/states/changed`` fires and the session settles to
        ``idle``.
    """
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _hold_in_startup_grace(monkeypatch)
    second = _Resuming(process_services)
    try:
        await _open_resuming(second, "1", DESKTOP, client_tools={"sessionStates": True})
        # Answer a first listing so startup grace starts.
        await second.rpc("1", "session/list", {"limit": 20})

        before = await second.rpc("1", "session/read", {"sessionId": session_id})
        assert before["state"]["session"]["status"]["type"] == "running"
        assert not second.listing.is_set()
        assert not second.resuming.is_set()

        await second.rpc("1", "session/leftTurns/interrupt", {})
        notice = await second._next(
            "1", lambda msg: msg.get("method") == "session/states/changed"
        )
        after_read = await second.rpc("1", "session/read", {"sessionId": session_id})
        after_list = await second.rpc(
            "1", "session/list", {"sessionIds": [session_id], "limit": 10}
        )

        assert notice["params"] == {"sessionId": session_id}
        assert after_read["state"]["session"]["status"]["type"] == "idle"
        assert after_list["items"][0]["status"]["type"] == "idle"
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_cursor_pagination_reuses_first_page_merge_when_left_turns_state_changes(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Two stored sessions, one left mid-turn waiting in startup grace.
    *Do*: Fetch page 1 (limit=1), the first listing, while LeftTurns waits
        for it in grace, let LeftTurns settle via interrupt, then fetch page 2
        using page 1's cursor.
    *Assert*: Page 2 reuses page 1's merged listing without rebuilding and
        returns the remaining session.
    """
    _calls, first_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    seeder = _Resuming(process_services)
    try:
        await seeder.open("9", **DESKTOP)
        second_started = await seeder.rpc(
            "9", "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
        )
        second_id = second_started["state"]["session"]["id"]
        await seeder.rpc(
            "9",
            "turn/start",
            {"sessionId": second_id, "message": [{"type": "text", "text": "hi"}]},
        )
        await _until_completed(seeder, "9", second_id)
    finally:
        await seeder.close()

    await process_services.left_turns.close()
    _hold_in_startup_grace(monkeypatch)
    from tests.stubs.process_services import fake_process_services
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )

    services = fake_process_services()
    server = _Resuming(services)
    builds = 0
    orig_build = UnifiedHarnessBackendHostAdapter._build_merged_listing

    async def counting_build(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal builds
        if not args[0].interrupted:
            builds += 1
        return await orig_build(self, *args, **kwargs)

    monkeypatch.setattr(
        UnifiedHarnessBackendHostAdapter, "_build_merged_listing", counting_build
    )
    try:
        await _open_resuming(server, "1", DESKTOP)
        builds = 0
        page1 = await server.rpc("1", "session/list", {"limit": 1})
        assert len(page1["items"]) == 1
        assert page1["nextCursor"] is not None
        assert builds == 1
        assert not server.listing.is_set()
        assert not server.resuming.is_set()

        await server.rpc("1", "session/leftTurns/interrupt", {})
        builds = 0
        page2 = await server.rpc(
            "1", "session/list", {"limit": 1, "cursor": page1["nextCursor"]}
        )
        assert builds == 0
        assert {page1["items"][0]["id"], page2["items"][0]["id"]} == {
            first_id,
            second_id,
        }
    finally:
        await server.close()
        await services.close()
