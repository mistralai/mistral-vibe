"""A session another one started replies to it when a turn that session
started ends.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import replace
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import respx

from mistralai_vibe_local_harness.protocol import (
    RustEnabledModelWait,
    RustProvidedToolCall,
    RustProvidedToolCallAction,
    RustToolFailedEvent,
    RustToolSucceededEvent,
)
import mistralai_vibe_local_harness.session_protocol as harness_session_protocol
from tests.app_server.test_unified_harness_backend_adapter import (
    _BOT_HOSTS,
    _harness_backend_host,
)
from tests.conftest import build_test_vibe_config
from tests.constants import (
    CHAT_COMPLETIONS_PATH,
    CONNECTORS_BOOTSTRAP_PATH,
    MISTRAL_BASE_URL,
)
from tests.stubs.mistral_responses import mistral_completion
from vibe.app_server import (
    _session_follower,
    _session_reply,
    _unified_harness_backend_adapter,
)
from vibe.app_server._connection_protocol import ClientCapabilities
from vibe.app_server._local_projects import LocalProjectStore
from vibe.app_server._provided_tools import VIBE_TOOL_GROUP
from vibe.app_server._served_session_peers import ServedSessionPeers
from vibe.app_server._session_hosts import HostedSendParams
from vibe.app_server._session_peer_routing import ChannelPeerRouting
from vibe.app_server._session_peers import SessionPeerError
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server._vibe_bot_session_policy import MAX_BOT_REPLY_CHARS
from vibe.app_server._worktree_session import WorktreeResolution
from vibe.app_server.models import (
    PublicMessageEntry,
    PublicSessionProject,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    AgentConfig,
    CallbackResult,
    CallbackResultParams,
    PeerSessionStatus,
    PeerSessionSummary,
    SessionArchiveParams,
    SessionBotApprovalParams,
    SessionHistoryClearParams,
    SessionListParams,
    SessionMessageSender,
    SessionOptions,
    SessionPeerListParams,
    SessionPeerListResponse,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
    SessionProjectStamp,
    SessionReadParams,
    SessionResumeParams,
    SessionStartParams,
    SessionStartTurn,
    SessionTextContentBlock,
    TurnEnqueueParams,
    TurnInterruptParams,
    TurnStartParams,
    TurnUserInputEntry,
)
from vibe.core.config import SessionLoggingConfig
from vibe.core.types import OwedReply
from vibe.user_content import UserDisplayContent

_PARENT = "parent-1"
_BOT_THREAD = "vibebot:vibe-bot--u1--default:local_c:1"
_WAIT_SECONDS = 10.0


@pytest.fixture(autouse=True, params=["direct", "session_api"])
def _runtime_path(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sessions run on the Session API unless the switch turns it off."""
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API",
        "true" if request.param == "session_api" else "false",
    )


class _Peers:
    """Records the replies; answers nothing else."""

    def __init__(
        self,
        *,
        session_peers: bool = True,
        refusal: SessionPeerError | None = None,
        status: PeerSessionStatus | None = "idle",
        title: str | None = None,
    ) -> None:
        self.sends: list[SessionPeerSendParams] = []
        self.waits: list[SessionPeerWaitingParams] = []
        # Each send, in order: a reply's text, or ``waiting`` for a wait.
        self.order: list[str] = []
        self.lists: list[SessionPeerListParams] = []
        self.bot_approvals: list[SessionBotApprovalParams] = []
        # What a listing of the whole project answers.
        self.project: list[str] = []
        self.sent = asyncio.Event()
        self._session_peers = session_peers
        self._refusal = refusal
        self._status: PeerSessionStatus | None = status
        self._title = title
        self.wait_failures: list[Exception] = []
        self.hold_waits: asyncio.Event | None = None

    def client_capabilities(self) -> ClientCapabilities:
        return ClientCapabilities(session_peers=self._session_peers)

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        self.lists.append(params)
        status = self._status
        return SessionPeerListResponse(
            sessions=[]
            if status is None
            else [
                PeerSessionSummary(
                    session_id=session_id, status=status, title=self._title
                )
                for session_id in (
                    self.project if params.session_ids is None else params.session_ids
                )
            ]
        )

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        self.sends.append(params)
        self.order.append(params.text)
        self.sent.set()
        if self._refusal is not None:
            raise self._refusal
        return SessionPeerSendResponse(
            session_id=params.target_session_id, queued=False
        )

    async def report_bot_approval(self, params: SessionBotApprovalParams) -> None:
        self.bot_approvals.append(params)

    async def tell_peer_session_waiting(self, params: SessionPeerWaitingParams) -> None:
        if self.hold_waits is not None:
            await self.hold_waits.wait()
        if self.wait_failures:
            raise self.wait_failures.pop(0)
        self.waits.append(params)
        self.order.append("waiting")


def _answers(respx_mock: respx.MockRouter, *texts: str) -> None:
    """The model answers each request with the next text, the last one after."""
    remaining = list(texts)

    def answer(_request: httpx.Request) -> httpx.Response:
        text = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        chunk = mistral_completion(text)
        chunk["object"] = "chat.completion.chunk"
        [choice] = chunk["choices"]
        choice["delta"] = {"role": "assistant", "content": text}
        del choice["message"]
        return httpx.Response(
            200,
            content=b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]",
            headers={"Content-Type": "text/event-stream"},
        )

    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=answer
    )


def _waits_then_answers(respx_mock: respx.MockRouter, *, waits: int = 1) -> list[str]:
    """The model calls `wait` for an hour, then answers, `waits` times; the
    requests it got.
    """
    requests: list[str] = []
    calls = iter([("wait", {"timeout_ms": 3_600_000}), ("text", "Thanks.")] * waits)

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request.content.decode())
        kind, value = next(calls, ("text", "Thanks."))
        if kind == "wait":
            delta: dict[str, Any] = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "wait-1",
                        "index": 0,
                        "type": "function",
                        "function": {"name": "wait", "arguments": json.dumps(value)},
                    }
                ],
            }
            finish = "tool_calls"
        else:
            delta = {"role": "assistant", "content": value}
            finish = "stop"
        chunk = mistral_completion("")
        chunk["object"] = "chat.completion.chunk"
        [choice] = chunk["choices"]
        choice["delta"] = delta
        choice["finish_reason"] = finish
        del choice["message"]
        return httpx.Response(
            200,
            content=b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]",
            headers={"Content-Type": "text/event-stream"},
        )

    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=answer
    )
    return requests


async def _waiting_turn(host: Any) -> Any:
    """A session the user wrote to, its model blocked in `wait`."""
    session = (await host.start(SessionStartParams())).backend
    turn = await session.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="Start a session and wait for it")],
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _until(lambda: "self.wait" in str(_open_actions(session)))
    return session


def _host(
    tmp_path: Path,
    peers: _Peers,
    *,
    waits: bool = False,
    asks: bool = False,
    logs: bool = True,
) -> Any:
    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(
            enabled=logs, save_dir=str(tmp_path / "sessions")
        )
    )
    return cast(
        Any,
        _harness_backend_host(
            config,
            session_peers=peers,
            core_config=_offering_wait if waits else None,
            tool_modes={"file_system.bash": "ask"} if asks else None,
            session_hosts=_BOT_HOSTS,
        ),
    )


def _offering_wait(config: Any) -> Any:
    tools = config.settings.tools.model_copy(
        update={"model_wait": RustEnabledModelWait(external_input=True)}
    )
    return config.model_copy(
        update={"settings": config.settings.model_copy(update={"tools": tools})}
    )


async def _start_child(
    host: Any, text: str = "Find a funny article", *, starter: str = _PARENT
) -> Any:
    started = await host.start(
        SessionStartParams(
            started_by_session_id=starter,
            first_turn=SessionStartTurn(message=[TextContentBlock(text=text)]),
            hops=2,
        )
    )
    backend = started.backend
    turn = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text=text)]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    return backend


async def _send_user_turn(backend: Any, text: str) -> None:
    turn = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text=text)]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _settled(backend)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(_WAIT_SECONDS):
        while not condition():
            await asyncio.sleep(0.02)


async def _settled(backend: Any) -> None:
    await backend._session._wait_for_pending_turns()
    await _replies_sent(backend)


async def _replies_sent(backend: Any) -> None:
    while backend._replies_in_flight:
        await asyncio.gather(
            *backend._replies_in_flight.values(), return_exceptions=True
        )
        # A gather of done tasks does not yield, and the done callbacks that
        # drop them from the dict only run once the loop turns.
        await asyncio.sleep(0)


async def _send(backend: Any, params: TurnEnqueueParams) -> None:
    result = await backend.enqueue_turn(
        params.model_copy(update={"session_id": backend.session_id})
    )
    if result.after_response is not None:
        result.after_response()
    await _settled(backend)


def _open_actions(backend: Any) -> list[Any]:
    runtime = backend._session._session._runtime
    return [] if runtime is None else list(runtime.inspection.pending_actions)


def _from(sender: str) -> SessionMessageSender:
    return SessionMessageSender(session_id=sender, title="Parent")


def _message(text: str, **kwargs: Any) -> TurnEnqueueParams:
    return TurnEnqueueParams(
        session_id="unused",
        idempotency_key=f"key-{text}",
        entries=[
            TurnUserInputEntry(
                entry_id=f"key-{text}", content=[SessionTextContentBlock(text=text)]
            )
        ],
        **kwargs,
    )


@pytest.mark.asyncio
async def test_a_handed_task_replies_once_with_its_final_message(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session another one started with a task.
    *Do*: Its task's turn ends with an answer.
    *Assert*: It sends that answer back to its starter once, as a reply that
        starts a turn there, one hop further, once nothing runs here.
    """
    # Prepare
    _answers(respx_mock, "Found one about a cat.")
    peers = _Peers()
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    await _settled(child)

    # Assert
    [reply] = peers.sends
    assert reply.target_session_id == _PARENT
    assert reply.text == "Found one about a cat."
    assert reply.reply is True
    assert reply.delivery == "start_turn"
    assert reply.hops == 3
    assert reply.sender.session_id == child.session_id
    assert not child._session.has_turn_work
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_handed_task_shows_as_a_message_from_its_starter(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session another one started with a task, which ended.
    *Do*: The user sends it a message of their own.
    *Assert*: History marks the task as a message from the starter, for
        clients to show, and the user's message as theirs.
    """
    # Prepare
    _answers(respx_mock, "Found one about a cat.", "You're welcome.")
    host = _host(tmp_path, _Peers())
    child = await _start_child(host)
    await _settled(child)

    # Do
    await _send_user_turn(child, "Thanks")

    # Assert
    read = await child.read(SessionReadParams(session_id=child.session_id))
    assert [
        entry.user_display_content and entry.user_display_content.content
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ] == [[{"type": "vibe.session_message", "sessionId": _PARENT}], None]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_detached_start_shows_its_task_as_a_message_from_its_starter(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session another one started detached, which owes it no
        report.
    *Do*: Its first turn runs the task.
    *Assert*: History still marks the task as a message from the starter.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    host = _host(tmp_path, _Peers())
    parent = (await host.start(SessionStartParams())).backend
    started = await host.start(
        SessionStartParams(
            spawned_by_session_id=parent.session_id,
            first_turn=SessionStartTurn(message=[TextContentBlock(text="Tidy up")]),
            hops=1,
        )
    )
    child = started.backend

    # Do
    await _send_user_turn(child, "Tidy up")

    # Assert
    read = await child.read(SessionReadParams(session_id=child.session_id))
    assert [
        entry.user_display_content and entry.user_display_content.content
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ] == [[{"type": "vibe.session_message", "sessionId": parent.session_id}]]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_detached_starters_task_and_messages_are_delegated_requests(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session another one started detached.
    *Do*: Its first turn runs the task; then its starter sends it a message.
    *Assert*: Smart approve takes each as the request, delegated by the
        starter, as it does for a session started attached.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    host = _host(tmp_path, _Peers())
    parent = (await host.start(SessionStartParams())).backend
    started = await host.start(
        SessionStartParams(
            spawned_by_session_id=parent.session_id,
            first_turn=SessionStartTurn(message=[TextContentBlock(text="Tidy up")]),
            hops=1,
        )
    )
    child = started.backend

    # Do
    await _send_user_turn(child, "Tidy up")
    task = host._host.request_in_force(child.session_id)
    await _send(
        child, _message("Now the docs", sender=_from(parent.session_id), hops=1)
    )
    message = host._host.request_in_force(child.session_id)

    # Assert
    assert task is not None
    assert (task.text, task.delegated) == ("Tidy up", True)
    assert message is not None
    assert message.text.endswith("Now the docs\n</session_message>")
    assert message.delegated
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_handed_task_from_a_starter_named_only_as_started_by_is_delegated(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session another one started, whose starter it knows only
        as `started_by`, with no spawn recorded.
    *Do*: Its first turn runs the handed task.
    *Assert*: Smart approve takes the task as the starter's delegated request,
        not as another session's message.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    host = _host(tmp_path, _Peers())
    started = await host.start(
        SessionStartParams(
            started_by_session_id=_PARENT,
            first_turn=SessionStartTurn(message=[TextContentBlock(text="Tidy up")]),
            hops=2,
        )
    )
    child = started.backend
    child._spawned_by = None
    assert child.spawned_by_session_id is None
    assert child.started_by_session_id == _PARENT

    # Do
    await _send_user_turn(child, "Tidy up")

    # Assert
    request = host._host.request_in_force(child.session_id)
    assert request is not None
    assert request.text.startswith("Tidy up")
    assert request.delegated
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_handed_task_with_an_attachment_is_a_delegated_request(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session another one started.
    *Do*: Its task arrives with display content of its own, an attachment.
    *Assert*: Smart approve takes the task as the starter's delegated request.
    """
    # Prepare
    _answers(respx_mock, "Read it.")
    host = _host(tmp_path, _Peers())
    display = UserDisplayContent(
        version="1",
        host="vibe",
        content=[
            {"type": "text", "text": "Read the log"},
            {
                "type": "attachment",
                "fileId": "0b5c9ad0-6a3e-4b0f-9a59-3f0f5d1f2c11",
                "name": "ci.log",
                "mimeType": "text/plain",
                "size": 12,
            },
        ],
    )
    started = await host.start(
        SessionStartParams(
            started_by_session_id=_PARENT,
            first_turn=SessionStartTurn(message=[TextContentBlock(text="Read")]),
            hops=2,
        )
    )
    child = started.backend

    # Do
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id,
            message=[TextContentBlock(text="Read the log")],
            user_display_content=display,
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _settled(child)

    # Assert
    request = host._host.request_in_force(child.session_id)
    assert request is not None
    assert request.text.startswith("Read the log")
    assert request.delegated
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_message_from_a_starter_that_was_cleared_is_a_delegated_request(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session another one started, whose starter then cleared its
        history and so runs under a new id.
    *Do*: The starter sends it a message.
    *Assert*: Smart approve still takes the message as the starter's delegated
        request.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    host = _host(tmp_path, _Peers())
    parent = (await host.start(SessionStartParams())).backend
    await _send_user_turn(parent, "Start a helper")
    started = await host.start(
        SessionStartParams(
            started_by_session_id=parent.session_id,
            first_turn=SessionStartTurn(message=[TextContentBlock(text="Tidy up")]),
            hops=1,
        )
    )
    child = started.backend
    await _send_user_turn(child, "Tidy up")
    cleared = (
        await host.clear_history(
            parent, SessionHistoryClearParams(session_id=parent.session_id)
        )
    ).backend
    await _send_user_turn(cleared, "Carry on")
    assert cleared.session_id != parent.session_id

    # Do
    await _send(
        child, _message("Now the docs", sender=_from(cleared.session_id), hops=1)
    )

    # Assert
    request = host._host.request_in_force(child.session_id)
    assert request is not None
    assert request.text.endswith("Now the docs\n</session_message>")
    assert request.delegated
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_handed_task_with_its_own_display_content_keeps_it(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session another one started.
    *Do*: Its task arrives with display content of its own, an attachment.
    *Assert*: History keeps that content as it came, with no sender marker,
        so clients still show the attachment.
    """
    # Prepare
    _answers(respx_mock, "Read it.")
    host = _host(tmp_path, _Peers())
    display = UserDisplayContent(
        version="1",
        host="vibe",
        content=[
            {"type": "text", "text": "Read the log"},
            {
                "type": "attachment",
                "fileId": "0b5c9ad0-6a3e-4b0f-9a59-3f0f5d1f2c11",
                "name": "ci.log",
                "mimeType": "text/plain",
                "size": 12,
            },
        ],
    )
    started = await host.start(
        SessionStartParams(
            started_by_session_id=_PARENT,
            first_turn=SessionStartTurn(message=[TextContentBlock(text="Read")]),
            hops=2,
        )
    )
    child = started.backend

    # Do
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id,
            message=[TextContentBlock(text="Read the log")],
            user_display_content=display,
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _settled(child)

    # Assert
    read = await child.read(SessionReadParams(session_id=child.session_id))
    [task] = [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert task.user_display_content is not None
    assert task.user_display_content.content == display.content
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_task_a_vibebot_thread_handed_over_replies_without_session_tools(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A client that offers no session tools (`sessionPeers` off).
    *Do*: A Vibebot thread starts a session with a task, which ends.
    *Assert*: The reply still goes back to the bot, and the task does not
        tell the model to use `send_to_session`, which it does not have.
    """
    # Prepare
    requests = _waits_then_answers(respx_mock)
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=lambda request: (
            requests.append(request.content.decode()),
            httpx.Response(
                200,
                content=b"data: "
                + json.dumps(_chunk("ALLOWQA")).encode()
                + b"\n\ndata: [DONE]",
                headers={"Content-Type": "text/event-stream"},
            ),
        )[1]
    )
    peers = _Peers(session_peers=False)
    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(
            enabled=True, save_dir=str(tmp_path / "sessions")
        )
    )
    host = cast(
        Any, _harness_backend_host(config, reply_route=peers, session_hosts=_BOT_HOSTS)
    )
    bot_thread = "vibebot:vibe-bot--u1--default:local_typescript:1:a:0:tool:0"

    # Do
    started = await host.start(
        SessionStartParams(
            started_by_session_id=bot_thread,
            first_turn=SessionStartTurn(message=[TextContentBlock(text="Say it")]),
        )
    )
    child = started.backend
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id, message=[TextContentBlock(text="Say it")]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _settled(child)

    # Assert
    [reply] = peers.sends
    assert (reply.target_session_id, reply.text) == (bot_thread, "ALLOWQA")
    assert "send_to_session" not in requests[0]
    # A bot thread is not a session clients could name as the sender.
    read = await child.read(SessionReadParams(session_id=child.session_id))
    assert all(
        entry.user_display_content is None
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    )
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_a_vibebot_thread_refuses_is_settled_without_session_tools(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: No session tools (`sessionPeers` off); the bot refuses the reply.
    *Do*: A task a Vibebot thread handed over ends.
    *Assert*: The refusal is final: the reply is sent once and owed no more.
    """
    # Prepare
    _answers(respx_mock, "ALLOWQA")
    peers = _Peers(
        session_peers=False,
        refusal=SessionPeerError("no local thread in this bot", final=True),
    )
    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(
            enabled=True, save_dir=str(tmp_path / "sessions")
        )
    )
    host = cast(
        Any, _harness_backend_host(config, reply_route=peers, session_hosts=_BOT_HOSTS)
    )

    # Do
    started = await host.start(
        SessionStartParams(
            started_by_session_id="vibebot:vibe-bot--u1--default:local_c:1",
            first_turn=SessionStartTurn(message=[TextContentBlock(text="Say it")]),
        )
    )
    child = started.backend
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id, message=[TextContentBlock(text="Say it")]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    async with asyncio.timeout(_WAIT_SECONDS):
        await _settled(child)

    # Assert
    assert len(peers.sends) == 1
    assert child._owed_replies() == []
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("to_session_id", "sent_chars"),
    [
        ("vibebot:vibe-bot--u1--default:local_c:1", MAX_BOT_REPLY_CHARS),
        ("parent-1", 20_000),
    ],
)
async def test_only_a_vibebot_thread_gets_a_long_reply_cut_to_what_it_keeps(
    to_session_id: str, sent_chars: int
) -> None:
    peers = _Peers()
    route = _session_reply.ReplyRoute(
        peers=cast(Any, peers),
        hosts=_BOT_HOSTS,
        session_id="child-1",
        sender=lambda: _async_value(_from("child-1")),
        busy=lambda: False,
        final_message=lambda _turn_id: _async_value(None),
    )

    sent = await _session_reply.send_reply(
        route, OwedReply(to_session_id=to_session_id, turn_id="turn-1"), "x" * 20_000
    )

    assert sent == "delivered"
    assert [len(send.text) for send in peers.sends] == [sent_chars]


async def _async_value[T](value: T) -> T:
    return value


def _chunk(text: str) -> dict[str, Any]:
    chunk = mistral_completion(text)
    chunk["object"] = "chat.completion.chunk"
    [choice] = chunk["choices"]
    choice["delta"] = {"role": "assistant", "content": text}
    del choice["message"]
    return chunk


@pytest.mark.asyncio
async def test_a_handed_task_that_fails_at_once_still_replies(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A model that refuses every request.
    *Do*: Another session starts a session with a task.
    *Assert*: The task's turn fails at once, and its starter hears so once.
    """
    # Prepare
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(400, json={"message": "Bad request"})
    )
    peers = _Peers()
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host, starter=_BOT_THREAD)
    await _settled(child)

    # Assert
    [reply] = peers.sends
    assert reply.text.startswith("Its turn failed")
    assert isinstance(reply, HostedSendParams)
    assert reply.reply_outcome == "failed"
    assert child._owed_replies() == []
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_handed_task_the_user_stops_replies_that_the_user_stopped_it(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose model waits in its task's turn.
    *Do*: The user stops that turn.
    *Assert*: Its starter hears the turn was interrupted, by the user.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _start_child(host, starter=_BOT_THREAD)
    await _until(lambda: "self.wait" in str(_open_actions(child)))
    [owed] = child._owed_replies()

    # Do
    result = await child.interrupt_turn(
        TurnInterruptParams(session_id=child.session_id, expected_turn_id=owed.turn_id)
    )
    if result.after_response is not None:
        result.after_response()
    await _until(lambda: bool(peers.sends))
    await _settled(child)

    # Assert
    [reply] = peers.sends
    assert isinstance(reply, HostedSendParams)
    assert reply.reply_outcome == "interrupted"
    assert reply.text.startswith("The user stopped its turn")
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_handed_task_the_app_stops_never_says_the_user_stopped_it(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose model waits in its task's turn.
    *Do*: The app stops, and a new host resumes the session, stopping the
        turn the app left.
    *Assert*: Its starter hears the turn was stopped, not that the user
        stopped it.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    child = await _start_child(host, starter=_BOT_THREAD)
    await _until(lambda: "self.wait" in str(_open_actions(child)))
    session_id = child.session_id

    # Do
    await host.shutdown()
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    resumed = (
        await host.resume(
            SessionResumeParams(session_id=session_id, interrupt_left_turn=True)
        )
    ).backend
    await _until(lambda: bool(peers.sends))
    await _replies_sent(resumed)

    # Assert
    [reply] = peers.sends
    assert isinstance(reply, HostedSendParams)
    assert reply.reply_outcome == "interrupted"
    assert reply.text.startswith("Its turn was stopped")
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_another_session_started_replies_to_that_session(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task already replied.
    *Do*: Its starter sends a follow-up that starts a turn, then another
        session leaves a message for its next turn.
    *Assert*: Only the follow-up's turn replies, to its sender.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await _settled(child)

    # Do
    await _send(child, _message("Find another", sender=_from("other-1"), hops=1))
    await _send(child, _message("Thanks", sender=_from(_PARENT), delivery="queue"))

    # Assert
    assert [send.target_session_id for send in peers.sends] == [_PARENT, "other-1"]
    assert peers.sends[1].hops == 2
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_message_joining_a_turn_owed_to_its_sender_adds_no_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn owes its starter a
        reply.
    *Do*: The starter's follow-up joins that turn, then the turn ends.
    *Assert*: One reply, one hop past the longer chain.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    [owed] = child._owed_replies()

    # Do
    await child._owe_reply(_PARENT, owed.turn_id, 5)
    await _settled(child)

    # Assert
    [reply] = peers.sends
    assert reply.hops == 6
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_the_user_or_a_reply_started_does_not_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task already replied.
    *Do*: The user writes to it; then a reply from a session it messaged
        starts a turn on it.
    *Assert*: Neither turn replies, so two sessions cannot keep replying to
        each other.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await _settled(child)

    # Do
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id, message=[TextContentBlock(text="Hi")]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _settled(child)
    await _send(
        child, _message("Finished its turn.", sender=_from("other-1"), reply=True)
    )

    # Assert
    assert [send.target_session_id for send in peers.sends] == [_PARENT]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_message_joining_a_turn_the_user_started_owes_no_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session waiting in a turn the user started.
    *Do*: A session it started asks it something mid-task, which joins that
        turn and wakes it, and the turn ends.
    *Assert*: Nothing goes back to the asking session: the user's turn
        answers the user, and only a turn a session started replies to it.
    """
    # Prepare
    requests = _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    parent = await _waiting_turn(host)

    # Do
    await _send(parent, _message("Which language?", sender=_from("child-1")))

    # Assert
    assert "Which language?" in requests[-1]
    assert parent._owed_replies() == []
    assert peers.sends == []
    await host.shutdown()


async def _owing_turn(host: Any, started_by: str) -> Any:
    """A session in a turn that owes `_PARENT` its reply, its model waiting."""
    if started_by == "task":
        child = await _start_child(host)
    else:
        child = (await host.start(SessionStartParams())).backend
        message = _message("Merge it", sender=_from(_PARENT), hops=1)
        result = await child.enqueue_turn(
            message.model_copy(update={"session_id": child.session_id})
        )
        if result.after_response is not None:
            result.after_response()
    await _until(lambda: "self.wait" in str(_open_actions(child)))
    return child


async def _send_to_session(host: Any, child: Any, **arguments: Any) -> Any:
    """Through the executor the session's model calls."""
    group = host._host._provided_tool_groups[VIBE_TOOL_GROUP]
    return await group.factory(child.session_id)(
        RustProvidedToolCallAction(
            action_id="send",
            turn_id="turn-1",
            call_id="call-send",
            call=RustProvidedToolCall(
                group_name=VIBE_TOOL_GROUP,
                tool_name="send_to_session",
                arguments={"message": "PR merged.", **arguments},
            ),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("started_by", ["task", "message"])
@pytest.mark.parametrize(
    "arguments",
    [
        {"delivery": "start_turn"},
        {"delivery": "queue"},
        {"session_id": _PARENT, "delivery": "start_turn"},
    ],
)
async def test_a_turn_owing_its_sender_a_reply_cannot_also_message_it(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    started_by: str,
    arguments: dict[str, str],
) -> None:
    """*Prepare*: A session in a turn a task or a message from another
        session started, still running.
    *Do*: The turn messages that session, as a brief asking for a report
        tells it to.
    *Assert*: Refused: the turn's final message is the one reply, so a
        report cannot arrive twice nor start a turn that replies back.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, started_by)

    # Do
    if started_by == "message":
        arguments = {"session_id": _PARENT, **arguments}
    sent = await _send_to_session(host, child, **arguments)

    # Assert
    assert isinstance(sent, RustToolFailedEvent)
    assert sent.result.error.details == {"reason": "reply_pending"}
    assert peers.sends == []
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_owing_a_reply_still_messages_other_sessions(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn is still running.
    *Do*: The turn messages a session other than its starter.
    *Assert*: The message goes out.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")

    # Do
    sent = await _send_to_session(
        host, child, session_id="other-1", delivery="start_turn"
    )

    # Assert
    assert isinstance(sent, RustToolSucceededEvent)
    assert [send.target_session_id for send in peers.sends] == ["other-1"]
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("started_by", ["task", "message"])
async def test_a_turn_owes_its_reply_before_its_first_tool_call(
    tmp_path: Path, respx_mock: respx.MockRouter, started_by: str
) -> None:
    """*Prepare*: A session about to start a turn that will owe `_PARENT`
        its reply.
    *Do*: The runtime runs the turn while the start is still answering, as
        the Session API may.
    *Assert*: A tool call made then cannot message `_PARENT` either: it
        gets the one reply.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = (
        await host.start(
            SessionStartParams(
                started_by_session_id=_PARENT if started_by == "task" else None,
                first_turn=SessionStartTurn(message=[TextContentBlock(text="Fix it")])
                if started_by == "task"
                else None,
                hops=2,
            )
        )
    ).backend
    refused: list[Any] = []
    start = child._start_turn

    async def starting(*args: Any, **kwargs: Any) -> Any:
        refused.append(
            await _send_to_session(
                host, child, session_id=_PARENT, delivery="start_turn"
            )
        )
        return await start(*args, **kwargs)

    child._start_turn = starting

    # Do
    if started_by == "task":
        turn = await child.start_turn(
            TurnStartParams(
                session_id=child.session_id, message=[TextContentBlock(text="Fix it")]
            )
        )
        if turn.after_response is not None:
            turn.after_response()
        await _settled(child)
    else:
        await _send(child, _message("Fix it", sender=_from(_PARENT), hops=1))

    # Assert
    [sent] = refused
    assert isinstance(sent, RustToolFailedEvent)
    assert sent.result.error.details == {"reason": "reply_pending"}
    assert [send.reply for send in peers.sends] == [True]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_start_owing_nothing_leaves_another_starts_reply_owed(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session starting a turn that will owe `_PARENT` its reply.
    *Do*: A user's start and a second message start overlap it and end.
    *Assert*: The first start still owes its reply until it ends itself.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    host = _host(tmp_path, _Peers())
    child = (await host.start(SessionStartParams())).backend

    # Do
    with child._owing_reply_on_start(_PARENT):
        with child._owing_reply_on_start(None), child._owing_reply_on_start(_PARENT):
            pass
        during = child.owes_reply_to("turn-1")
    after = child.owes_reply_to("turn-1")

    # Assert
    assert during == frozenset({_PARENT})
    assert after == frozenset()
    await host.shutdown()


async def _call_vibe_tool(
    host: Any,
    child: Any,
    tool: str,
    *,
    turn_id: str | None = None,
    caller: str | None = None,
    **arguments: Any,
) -> Any:
    """In the session's running turn, as its model, or the subagent
    ``caller``, calls it.
    """
    group = host._host._provided_tool_groups[VIBE_TOOL_GROUP]
    return await group.factory(caller or child.session_id)(
        RustProvidedToolCallAction(
            action_id=f"{tool}-{len(arguments)}",
            turn_id=turn_id or child._session.active_turn_id or "no-turn",
            call_id=f"call-{tool}",
            call=RustProvidedToolCall(
                group_name=VIBE_TOOL_GROUP, tool_name=tool, arguments=arguments
            ),
        )
    )


@pytest.mark.asyncio
async def test_a_message_to_the_session_that_started_it_is_a_report(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task already replied.
    *Do*: It messages its starter, as a loop reporting CI does, then
        another session.
    *Assert*: Only the message to its starter goes as a report.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await _settled(child)

    # Do
    await _call_vibe_tool(
        host, child, "send_to_session", message="CI green.", delivery="start_turn"
    )
    await _call_vibe_tool(
        host,
        child,
        "send_to_session",
        session_id="other-1",
        message="CI green.",
        delivery="start_turn",
    )

    # Assert
    assert [
        (send.target_session_id, send.reply, send.report) for send in peers.sends
    ] == [(_PARENT, True, False), (_PARENT, False, True), ("other-1", False, False)]
    await host.shutdown()


async def _start_by(host: Any, starter: Any, *, attached: bool = False) -> Any:
    started = await host.start(
        SessionStartParams(
            started_by_session_id=starter.session_id if attached else None,
            spawned_by_session_id=starter.session_id,
            first_turn=SessionStartTurn(
                message=[TextContentBlock(text="Babysit the PR")]
            ),
            hops=2,
        )
    )
    backend = started.backend
    turn = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id,
            message=[TextContentBlock(text="Babysit the PR")],
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _settled(backend)
    return backend


@pytest.mark.asyncio
async def test_a_message_a_detached_session_sends_its_starter_is_a_report(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session started detached, which owes its starter nothing,
        then the app restarts.
    *Do*: It messages the session that started it, naming none.
    *Assert*: The message reaches its starter as a report, and the session
        is still no child of it.
    """
    # Prepare
    _answers(respx_mock, "Watching CI.")
    host = _host(tmp_path, _Peers())
    starter = (await host.start(SessionStartParams())).backend
    detached = await _start_by(host, starter)
    detached_id = detached.session_id
    await host.shutdown()
    peers = _Peers()
    host = _host(tmp_path, peers)
    resumed = (await host.resume(SessionResumeParams(session_id=detached_id))).backend

    # Do
    await _call_vibe_tool(
        host,
        resumed,
        "send_to_session",
        turn_id="loop-turn",
        message="CI green.",
        delivery="start_turn",
    )

    # Assert
    assert [
        (send.target_session_id, send.reply, send.report) for send in peers.sends
    ] == [(starter.session_id, False, True)]
    assert resumed.started_by_session_id is None
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_detached_session_stays_apart_from_the_session_that_started_it(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session started detached, then the app restarts.
    *Do*: Its starter is archived with the sessions it started.
    *Assert*: The detached session is not archived, and may still start
        sessions of its own.
    """
    # Prepare
    _answers(respx_mock, "Watching CI.")
    host = _host(tmp_path, _Peers())
    starter = (await host.start(SessionStartParams())).backend
    await _send_user_turn(starter, "Start a babysitter")
    detached_id = (await _start_by(host, starter)).session_id
    starter_id = starter.session_id
    await host.shutdown()
    host = _host(tmp_path, _Peers())
    resumed = (await host.resume(SessionResumeParams(session_id=detached_id))).backend

    # Do
    archived = await host.archive(
        SessionArchiveParams(
            session_id=starter_id, archived=True, include_started_sessions=True
        )
    )

    # Assert
    assert archived.started_sessions is not None
    assert archived.started_sessions.archived == []
    assert resumed.starter_session_id == starter_id
    assert host.spawn_origin(detached_id).started_by is None
    await host.shutdown()


@pytest.mark.asyncio
async def test_list_sessions_started_by_me_lists_the_attached_and_detached_ones(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An orchestrator that started one session attached and one
        detached, next to a session it did not start.
    *Do*: It lists the sessions it started.
    *Assert*: The client is asked for those two only, and both are listed as
        started by it.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    orchestrator = (await host.start(SessionStartParams())).backend
    attached = await _start_by(host, orchestrator, attached=True)
    detached = await _start_by(host, orchestrator)
    await _send_user_turn((await host.start(SessionStartParams())).backend, "Hi")
    peers.lists.clear()

    # Do
    listed = await _call_vibe_tool(
        host, orchestrator, "list_sessions", turn_id="turn-1", started_by_me=True
    )

    # Assert
    assert isinstance(listed, RustToolSucceededEvent)
    [asked] = peers.lists
    assert set(asked.session_ids or []) == {attached.session_id, detached.session_id}
    assert {
        session.session_id: session.relation
        for session in SessionPeerListResponse.model_validate(
            listed.result.structured_content
        ).sessions
    } == {attached.session_id: "started_by_you", detached.session_id: "started_by_you"}
    await host.shutdown()


@pytest.mark.asyncio
async def test_list_sessions_started_by_me_still_names_a_cleared_child_by_its_first_id(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An orchestrator that started a session detached, whose
        history was then cleared, which gives it a new id here while the
        client keeps naming it by its first one.
    *Do*: The orchestrator lists the sessions it started, then asks about
        that session by its first id.
    *Assert*: The client is asked for that first id each time, and the
        session is never reported as one the orchestrator did not start.
    """
    # Prepare
    _answers(respx_mock, "Watching CI.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    orchestrator = (await host.start(SessionStartParams())).backend
    child = await _start_by(host, orchestrator)
    first_id = child.session_id
    cleared = (
        await host.clear_history(child, SessionHistoryClearParams(session_id=first_id))
    ).backend
    await _send_user_turn(cleared, "Keep watching")
    peers.lists.clear()

    # Do
    mine = await _call_vibe_tool(
        host, orchestrator, "list_sessions", turn_id="turn-1", started_by_me=True
    )
    named = await _call_vibe_tool(
        host,
        orchestrator,
        "list_sessions",
        turn_id="turn-1",
        started_by_me=True,
        session_ids=[first_id],
    )

    # Assert
    assert isinstance(mine, RustToolSucceededEvent)
    assert isinstance(named, RustToolSucceededEvent)
    assert peers.lists
    assert all(first_id in (asked.session_ids or []) for asked in peers.lists)
    assert (
        SessionPeerListResponse.model_validate(
            named.result.structured_content
        ).not_started_by_you
        == []
    )
    await host.shutdown()


@pytest.mark.asyncio
async def test_list_sessions_started_by_me_lists_a_child_before_its_first_turn_saves_it(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An orchestrator that just started a session detached, whose
        first turn has not run, so nothing of it is saved yet.
    *Do*: The orchestrator lists the sessions it started.
    *Assert*: That session is listed, as started by it.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    orchestrator = (await host.start(SessionStartParams())).backend
    child = (
        await host.start(
            SessionStartParams(spawned_by_session_id=orchestrator.session_id)
        )
    ).backend

    # Do
    listed = await _call_vibe_tool(
        host, orchestrator, "list_sessions", turn_id="turn-1", started_by_me=True
    )

    # Assert
    assert isinstance(listed, RustToolSucceededEvent)
    assert [
        (session.session_id, session.relation)
        for session in SessionPeerListResponse.model_validate(
            listed.result.structured_content
        ).sessions
    ] == [(child.session_id, "started_by_you")]
    await host.shutdown()


class _ServedPeers(_Peers):
    """Lists through the app server's own peers, over the real host."""

    def __init__(self) -> None:
        super().__init__()
        self.host: Any = None
        self.caller = ""

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        async def not_held(*_args: Any) -> None:
            return None

        async def no_request(*_args: Any) -> dict[str, Any]:
            raise AssertionError("a listing asks no stored session")

        return await ServedSessionPeers(
            ChannelPeerRouting(
                caller_session_id=self.caller,
                owner=None,
                list_sessions=self.host.list,
                held_by_caller=not_held,
                stored_request=no_request,
                storage_root=None,
                open_sessions=None,
                open_request=None,
                process_peers=None,
            )
        ).list(params)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stamped", "child_stamped"), [(False, False), (True, True), (True, False)]
)
async def test_list_sessions_finds_a_child_whose_worktree_is_still_being_set_up(
    tmp_path: Path, respx_mock: respx.MockRouter, stamped: bool, child_stamped: bool
) -> None:
    """*Prepare*: An orchestrator, in a project's folder, stamped with the
        project or not, started a session there, stamped or not, whose first
        turn waits for its new worktree, still being set up. A stamped session
        has already moved out of the project's folder, as its worktree does.
    *Do*: The orchestrator lists it by id, and lists the sessions it started.
    *Assert*: Both listings find it.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    folder = (tmp_path / "app").resolve()
    folder.mkdir()
    stamp = SessionProjectStamp(
        kind="local", id=LocalProjectStore().create(name="App", root_path=folder).id
    )
    project = stamp if stamped else None
    peers = _ServedPeers()
    host = _host(tmp_path, peers)
    peers.host = host
    in_folder = AgentConfig(cwd=str(folder))
    orchestrator = (
        await host.start(SessionStartParams(agent_config=in_folder, project=project))
    ).backend
    await _send_user_turn(orchestrator, "Start a session")
    peers.caller = orchestrator.session_id
    child = (
        await host.start(
            SessionStartParams(
                agent_config=in_folder,
                project=stamp if child_stamped else None,
                spawned_by_session_id=orchestrator.session_id,
            )
        )
    ).backend
    setup = asyncio.Event()

    async def worktree_setup() -> None:
        await setup.wait()

    child.defer_turns(worktree_setup())
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id,
            message=[TextContentBlock(text="Babysit the PR")],
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    if child_stamped:
        harness_session = child._session._session  # under the host's attachment
        moved = harness_session._session_metadata.relocated_to(str(tmp_path / "wt"))
        harness_session._session_metadata = moved

    # Do
    named = await _call_vibe_tool(
        host,
        orchestrator,
        "list_sessions",
        turn_id="turn-1",
        session_ids=[child.session_id],
    )
    mine = await _call_vibe_tool(
        host, orchestrator, "list_sessions", turn_id="turn-1", started_by_me=True
    )

    # Assert
    for listed in (named, mine):
        assert isinstance(listed, RustToolSucceededEvent), listed
        response = SessionPeerListResponse.model_validate(
            listed.result.structured_content
        )
        assert [s.session_id for s in response.sessions] == [child.session_id]
        assert response.not_found == []
    setup.set()
    await _until(lambda: child._session._reserved_turn_id is None)
    await _settled(child)
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "listed"),
    [
        ("no_turn", 0),
        ("setting_up", 1),
        ("setup_failed", 0),
        ("saving", 1),
        ("saved", 1),
    ],
)
async def test_a_new_worktree_child_is_listed_once_from_its_first_turn_until_saved(
    tmp_path: Path, respx_mock: respx.MockRouter, stage: str, listed: int
) -> None:
    """*Prepare*: An orchestrator, with nothing saved yet, started a session
        that has not sent a turn yet, or whose first turn waits for its new
        worktree, still being set up, failed to set up, set up and stored but
        not handed over yet, or set up and saved.
    *Do*: List the sessions, by its id and all of them.
    *Assert*: Each listing has it once while its first turn waits, while it is
        handed over and once saved, and not at all before a turn or after a
        failed setup.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    host = _host(tmp_path, _Peers())
    orchestrator = (await host.start(SessionStartParams())).backend
    child = (
        await host.start(
            SessionStartParams(spawned_by_session_id=orchestrator.session_id)
        )
    ).backend
    setup = asyncio.Event()

    async def worktree_setup() -> WorktreeResolution:
        await setup.wait()
        if stage == "setup_failed":
            raise RuntimeError("git worktree add failed")
        return WorktreeResolution(options=SessionOptions(cwd=child._session.cwd))

    stored = threading.Event()
    hand_over = threading.Event()
    harness_session = child._session._session  # under the host's attachment
    promote = harness_session._promote_on_start

    def promote_then_wait(binding: Any) -> Any:
        runtime = promote(binding)
        stored.set()
        hand_over.wait(timeout=30)
        return runtime

    if stage == "saving":
        harness_session._promote_on_start = promote_then_wait
    if stage != "no_turn":
        child.defer_turns(worktree_setup())
        turn = await child.start_turn(
            TurnStartParams(
                session_id=child.session_id,
                message=[TextContentBlock(text="Babysit the PR")],
            )
        )
        if turn.after_response is not None:
            turn.after_response()
    if stage in {"setup_failed", "saved"}:
        setup.set()
        await _until(lambda: child._session._reserved_turn_id is None)
        await _settled(child)
    if stage == "saved":
        assert not child._session.ephemeral
    if stage == "saving":
        setup.set()
        await _until(stored.is_set)

    # Do
    named = await host.list(SessionListParams(session_ids=[child.session_id]))
    everyone = await host.list(SessionListParams())
    hand_over.set()

    # Assert
    for listing in (named, everyone):
        assert [s.id for s in listing.items].count(child.session_id) == listed
    # Let a waiting first turn save before shutdown discards its session.
    setup.set()
    await _until(lambda: child._session._reserved_turn_id is None)
    await _settled(child)
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_saved_session_that_writes_no_sidecar_lists_under_its_open_project(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: With session logs off, so no sidecar is written, a session
        started in a project, outside its folders, and saved by its first turn.
    *Do*: List the sessions of the project.
    *Assert*: The session is listed, under the project.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    project = LocalProjectStore().create(name="App", root_path=tmp_path / "app")
    host = _host(tmp_path, _Peers(), logs=False)
    session = (
        await host.start(
            SessionStartParams(project=SessionProjectStamp(kind="local", id=project.id))
        )
    ).backend
    await _send_user_turn(session, "Hello")
    await _settled(session)
    assert not session._session.ephemeral

    # Do
    listed = await host.list(
        SessionListParams(projects=[PublicSessionProject(kind="local", id=project.id)])
    )

    # Assert
    assert [(s.id, s.project) for s in listed.items] == [
        (session.session_id, PublicSessionProject(kind="local", id=project.id))
    ]
    await host.shutdown()


@pytest.mark.asyncio
async def test_an_orchestrator_cleared_while_open_still_lists_the_sessions_it_started(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An orchestrator that started one session attached and one
        detached, then had its history cleared, which gives it a new id, and
        the app restarts.
    *Do*: Under its new id, it lists the sessions it started.
    *Assert*: Both are listed, as started by it.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    host = _host(tmp_path, _Peers())
    orchestrator = (await host.start(SessionStartParams())).backend
    await _send_user_turn(orchestrator, "Start two sessions")
    attached = await _start_by(host, orchestrator, attached=True)
    detached = await _start_by(host, orchestrator)
    await host.spawn_origin(orchestrator.session_id).remember_started("code-elsewhere")
    cleared = (
        await host.clear_history(
            orchestrator, SessionHistoryClearParams(session_id=orchestrator.session_id)
        )
    ).backend
    await _send_user_turn(cleared, "How are they doing?")
    cleared_id = cleared.session_id
    await host.shutdown()
    peers = _Peers()
    host = _host(tmp_path, peers)
    resumed = (await host.resume(SessionResumeParams(session_id=cleared_id))).backend

    # Do
    listed = await _call_vibe_tool(
        host, resumed, "list_sessions", turn_id="turn-1", started_by_me=True
    )

    # Assert
    assert isinstance(listed, RustToolSucceededEvent)
    assert {
        session.session_id: session.relation
        for session in SessionPeerListResponse.model_validate(
            listed.result.structured_content
        ).sessions
    } == {
        attached.session_id: "started_by_you",
        detached.session_id: "started_by_you",
        "code-elsewhere": "started_by_you",
    }
    await host.shutdown()


@pytest.mark.asyncio
async def test_list_sessions_started_by_me_lists_a_child_another_process_has_not_saved(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An orchestrator whose `start_session` just started a session
        that another process runs and has not saved yet, after a restart.
    *Do*: The orchestrator lists the sessions it started.
    *Assert*: That session is listed, by the id the client gave it.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    host = _host(tmp_path, _Peers())
    orchestrator = (await host.start(SessionStartParams())).backend
    await _send_user_turn(orchestrator, "Start a session elsewhere")
    await host.spawn_origin(orchestrator.session_id).remember_started("code-elsewhere")
    orchestrator_id = orchestrator.session_id
    await host.shutdown()
    peers = _Peers()
    host = _host(tmp_path, peers)
    resumed = (
        await host.resume(SessionResumeParams(session_id=orchestrator_id))
    ).backend

    # Do
    listed = await _call_vibe_tool(
        host, resumed, "list_sessions", turn_id="turn-1", started_by_me=True
    )

    # Assert
    assert isinstance(listed, RustToolSucceededEvent)
    assert [
        (session.session_id, session.relation)
        for session in SessionPeerListResponse.model_validate(
            listed.result.structured_content
        ).sessions
    ] == [("code-elsewhere", "started_by_you")]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_session_started_after_its_starter_was_cleared_names_it_by_its_first_id(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An orchestrator whose history was cleared, which gives it a new
        id here while the client keeps naming it by its first one, then starts
        a session detached.
    *Do*: That session messages its starter, naming none, and lists the
        project.
    *Assert*: The message goes to the first id, as a report, and the listing
        marks the session under that id as the one that started it.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    orchestrator = (await host.start(SessionStartParams())).backend
    await _send_user_turn(orchestrator, "Start a session")
    first_id = orchestrator.session_id
    cleared = (
        await host.clear_history(
            orchestrator, SessionHistoryClearParams(session_id=first_id)
        )
    ).backend
    await _send_user_turn(cleared, "Start another")
    child = await _start_by(host, cleared)
    peers.sends.clear()
    peers.project = [first_id]

    # Do
    await _call_vibe_tool(
        host,
        child,
        "send_to_session",
        turn_id="loop-turn",
        message="CI green.",
        delivery="start_turn",
    )
    listed = await _call_vibe_tool(host, child, "list_sessions", turn_id="loop-turn")

    # Assert
    assert [(send.target_session_id, send.report) for send in peers.sends] == [
        (first_id, True)
    ]
    assert isinstance(listed, RustToolSucceededEvent)
    assert [
        (session.session_id, session.relation)
        for session in SessionPeerListResponse.model_validate(
            listed.result.structured_content
        ).sessions
    ] == [(first_id, "started_you")]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_detached_session_lists_the_session_that_started_it(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session started detached, in a project with another one.
    *Do*: It lists the project.
    *Assert*: Its starter is listed as the session that started it, the other
        session with no relation.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    starter = (await host.start(SessionStartParams())).backend
    detached = (
        await host.start(SessionStartParams(spawned_by_session_id=starter.session_id))
    ).backend
    peers.project = [starter.session_id, "other-1"]

    # Do
    listed = await _call_vibe_tool(host, detached, "list_sessions", turn_id="turn-1")

    # Assert
    assert isinstance(listed, RustToolSucceededEvent)
    assert {
        session.session_id: session.relation
        for session in SessionPeerListResponse.model_validate(
            listed.result.structured_content
        ).sessions
    } == {starter.session_id: "started_you", "other-1": None}
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_a_report_started_owes_no_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An orchestrator session.
    *Do*: A session it started reports to it, which starts a turn.
    *Assert*: That turn's final message, written for the user, is not sent
        back to the reporting session.
    """
    # Prepare
    _answers(respx_mock, "Relayed to the user.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    orchestrator = (await host.start(SessionStartParams())).backend

    # Do
    await _send(
        orchestrator,
        _message("CI green.", sender=_from("child-1"), hops=2, report=True),
    )

    # Assert
    assert peers.sends == []
    assert orchestrator._owed_replies() == []
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_question_goes_back_as_the_reply_waiting_for_an_answer(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn is still running.
    *Do*: It asks its starter a question with `request_answer`, then its
        turn ends.
    *Assert*: One reply goes out, waiting for an answer, the question first.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")

    # Do
    asked = await _call_vibe_tool(
        host, child, "request_answer", question="Merge to main or to release?"
    )
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    # Assert
    assert isinstance(asked, RustToolSucceededEvent)
    [reply] = [send for send in peers.sends if send.target_session_id == _PARENT]
    assert reply.reply and reply.awaiting_answer
    assert reply.text.startswith("Merge to main or to release?")
    assert "Thanks." in reply.text
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_question_needs_a_turn_that_owes_a_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task already replied.
    *Do*: It calls `request_answer`.
    *Assert*: Refused, pointing at `send_to_session`.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await _settled(child)

    # Do
    asked = await _call_vibe_tool(host, child, "request_answer", question="Which?")

    # Assert
    assert isinstance(asked, RustToolFailedEvent)
    assert "send_to_session" in asked.result.error.message
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_question_saved_before_the_app_stops_still_waits_for_its_answer(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose ended turn asked its starter a
        question, the app stopping before its reply went out.
    *Do*: A new host resumes it.
    *Assert*: The reply goes out waiting for an answer, the question first.
    """
    # Prepare
    _answers(respx_mock, "Two ways to fix it.")
    host = _host(tmp_path, _Peers())
    child = await _start_child(host)
    child._reply_when_turn_ends = lambda _turn, **_kwargs: None
    await child._session._wait_for_pending_turns()
    [owed] = child._owed_replies()
    await child.request_answer(owed.turn_id, None, "Patch or revert?")
    session_id = child.session_id
    await host.shutdown()

    # Do
    peers = _Peers()
    host = _host(tmp_path, peers)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await _until(lambda: len(peers.sends) == 1)
    await _replies_sent(resumed)

    # Assert
    [reply] = peers.sends
    assert reply.awaiting_answer
    assert reply.text == "Patch or revert?\n\nTwo ways to fix it."
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_question_asked_while_the_turn_starts_goes_with_its_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session about to start its task's turn.
    *Do*: The turn asks a question before its owed reply is saved, as a
        runtime running the turn before answering lets it.
    *Assert*: The reply, once saved, goes out asking it.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = (
        await host.start(
            SessionStartParams(
                started_by_session_id=_PARENT,
                first_turn=SessionStartTurn(message=[TextContentBlock(text="Fix")]),
                hops=2,
            )
        )
    ).backend
    asking: list[asyncio.Task[Any]] = []
    start = child._start_turn

    async def starting(*args: Any, **kwargs: Any) -> Any:
        result = await start(*args, **kwargs)
        asking.append(
            asyncio.create_task(
                _call_vibe_tool(
                    host,
                    child,
                    "request_answer",
                    turn_id=result.response.turn.id,
                    question="Which branch?",
                )
            )
        )
        await asyncio.sleep(0.2)
        return result

    child._start_turn = starting

    # Do
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id, message=[TextContentBlock(text="Fix")]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    asked = await asking[0]
    await _until(lambda: "self.wait" in str(_open_actions(child)))
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    # Assert
    assert isinstance(asked, RustToolSucceededEvent)
    [reply] = [send for send in peers.sends if send.target_session_id == _PARENT]
    assert reply.awaiting_answer
    assert reply.text.startswith("Which branch?")
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_question_asked_before_the_turn_start_returns_goes_with_its_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session about to start its task's turn.
    *Do*: The turn asks a question while its start has not returned yet, as
        a runtime that runs the turn's first tool call before answering the
        start does.
    *Assert*: Accepted at once, the reply goes out asking it, and the
        session is listed as waiting for the answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = (
        await host.start(
            SessionStartParams(
                started_by_session_id=_PARENT,
                first_turn=SessionStartTurn(message=[TextContentBlock(text="Fix")]),
                hops=2,
            )
        )
    ).backend
    asked: list[Any] = []
    start = child._start_turn

    async def starting(*args: Any, **kwargs: Any) -> Any:
        result = await start(*args, **kwargs)
        async with asyncio.timeout(2):
            asked.append(
                await _call_vibe_tool(
                    host,
                    child,
                    "request_answer",
                    turn_id=result.response.turn.id,
                    question="Which branch?",
                )
            )
        return result

    child._start_turn = starting

    # Do
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id, message=[TextContentBlock(text="Fix")]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _until(lambda: "self.wait" in str(_open_actions(child)))
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    # Assert
    assert isinstance(asked[0], RustToolSucceededEvent)
    [reply] = [send for send in peers.sends if send.target_session_id == _PARENT]
    assert reply.awaiting_answer
    assert reply.text.startswith("Which branch?")
    assert (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_question_saved_as_the_turn_ends_goes_with_its_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn is still running.
    *Do*: It asks a question, and its turn ends while the question is still
        being written to disk.
    *Assert*: Accepted, and the reply goes out asking it.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    written = asyncio.Event()
    store = child._store_metadata_locked

    async def slow_store(metadata: Any) -> Any:
        if any(reply.question for reply in metadata.owed_replies):
            await written.wait()
        return await store(metadata)

    child._store_metadata_locked = slow_store

    # Do
    asking = asyncio.create_task(
        _call_vibe_tool(host, child, "request_answer", question="Which branch?")
    )
    await _until(child._metadata_lock.locked)
    woken = await child.enqueue_turn(
        _message("Go on", sender=_from("other-1"), hops=1).model_copy(
            update={"session_id": child.session_id}
        )
    )
    if woken.after_response is not None:
        woken.after_response()
    await _until(lambda: bool(child._replies_in_flight))
    written.set()
    asked = await asking
    await _settled(child)

    # Assert
    assert isinstance(asked, RustToolSucceededEvent)
    [reply] = [send for send in peers.sends if send.target_session_id == _PARENT]
    assert reply.awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["fails", "carries_no_reply"])
async def test_a_question_asked_by_a_start_that_owes_nothing_is_not_kept(
    tmp_path: Path, respx_mock: respx.MockRouter, start: str
) -> None:
    """*Prepare*: A started session about to start its task's turn, whose
        start fails, or whose client carries no replies.
    *Do*: The turn asks a question before its start returns.
    *Assert*: Refused when nothing would carry it, and nothing is kept for a
        start that ended. A start that fails afterwards ran no turn, so its
        question was accepted and is simply dropped.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    host = _host(tmp_path, _Peers(session_peers=start != "carries_no_reply"))
    child = (
        await host.start(
            SessionStartParams(
                started_by_session_id=_PARENT,
                first_turn=SessionStartTurn(message=[TextContentBlock(text="Fix")]),
                hops=2,
            )
        )
    ).backend
    asked: list[Any] = []
    inner = child._start_turn

    async def starting(*args: Any, **kwargs: Any) -> Any:
        result = await inner(*args, **kwargs)
        asked.append(
            await _call_vibe_tool(
                host,
                child,
                "request_answer",
                turn_id=result.response.turn.id,
                question="Which branch?",
            )
        )
        if start == "fails":
            raise RuntimeError("start failed")
        return result

    child._start_turn = starting

    # Do
    with contextlib.suppress(RuntimeError):
        turn = await child.start_turn(
            TurnStartParams(
                session_id=child.session_id, message=[TextContentBlock(text="Fix")]
            )
        )
        if turn.after_response is not None:
            turn.after_response()
    await _settled(child)

    # Assert
    expected = (
        RustToolFailedEvent if start == "carries_no_reply" else RustToolSucceededEvent
    )
    assert isinstance(asked[0], expected)
    assert child._questions_on_start == {}
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_replying_to_two_sessions_names_the_one_it_asks(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose running turn owes replies to its
        starter and to another session.
    *Do*: It asks without naming a session, then names the other one.
    *Assert*: The first is refused with both names; the second marks only
        the other session's reply.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    turn_id = child._session.active_turn_id
    await child._owe_reply("other-1", turn_id, 1)

    # Do
    unnamed = await _call_vibe_tool(host, child, "request_answer", question="Which?")
    named = await _call_vibe_tool(
        host, child, "request_answer", question="Which?", session_id="other-1"
    )

    # Assert
    assert isinstance(unnamed, RustToolFailedEvent)
    assert "other-1" in unnamed.result.error.message
    assert _PARENT in unnamed.result.error.message
    assert isinstance(named, RustToolSucceededEvent)
    assert {reply.to_session_id: reply.question for reply in child._owed_replies()} == {
        _PARENT: None,
        "other-1": "Which?",
    }
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_subagent_cannot_ask_for_the_session_it_runs_under(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn is still running.
    *Do*: A subagent under it calls `request_answer`, in that turn.
    *Assert*: Refused, and the session's own reply asks nothing.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    host._host.references_child = lambda root, session: (
        root == child.session_id and session == "subagent-1"
    )

    # Do
    asked = await _call_vibe_tool(
        host, child, "request_answer", caller="subagent-1", question="Which?"
    )

    # Assert
    assert isinstance(asked, RustToolFailedEvent)
    assert "subagent" in asked.result.error.message
    assert [reply.question for reply in child._owed_replies()] == [None]
    await host.shutdown()


@pytest.mark.parametrize(
    ("flags", "kind"),
    [
        ({}, None),
        ({"reply": True}, "reply"),
        ({"reply": True, "awaiting_answer": True}, "question"),
        ({"report": True}, "report"),
    ],
)
@pytest.mark.asyncio
async def test_clients_read_what_a_session_message_is(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    flags: dict[str, bool],
    kind: str | None,
) -> None:
    """*Prepare*: A session.
    *Do*: Another session sends it a reply, a question, a report, or a plain
        message.
    *Assert*: The message's display marker in its history names that kind,
        or none for a plain one.
    """
    # Prepare
    _answers(respx_mock, "Noted.")
    host = _host(tmp_path, _Peers())
    session = (await host.start(SessionStartParams())).backend

    # Do
    await _send(session, _message("Done", sender=_from(_PARENT), **flags))
    read = await session.read(SessionReadParams(session_id=session.session_id))

    # Assert
    [shown] = [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert shown.user_display_content is not None
    [marker] = shown.user_display_content.content
    assert marker.get("kind") == kind
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_session_waits_until_its_starter_answers(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn asked its starter a
        question.
    *Do*: Its turn ends, then the starter's answer starts its next turn.
    *Assert*: Listed as waiting for an answer once the question went out,
        and no longer once the answer arrived.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")

    # Do
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))
    waiting = await _listed(host, child.session_id)
    await _send(child, _message("main", sender=_from(_PARENT), hops=3))
    answered = await _listed(host, child.session_id)

    # Assert
    assert waiting.awaiting_answer
    assert not answered.awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["joins_a_turn", "queued"])
async def test_a_session_waits_for_its_answer_whatever_else_arrives(
    tmp_path: Path, respx_mock: respx.MockRouter, answer: str
) -> None:
    """*Prepare*: A started session whose question went back to its
        starter.
    *Do*: Another session's message starts a turn; then the starter's answer
        joins that turn, or waits for the next one.
    *Assert*: Still waiting for an answer after the other session's message,
        and no longer once the starter's answer arrived.
    """
    # Prepare
    _waits_then_answers(respx_mock, waits=2 if answer == "joins_a_turn" else 1)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    # Do
    other = _message("Status?", sender=_from("other-2"), hops=1)
    if answer == "joins_a_turn":
        result = await child.enqueue_turn(
            other.model_copy(update={"session_id": child.session_id})
        )
        if result.after_response is not None:
            result.after_response()
        await _until(lambda: "self.wait" in str(_open_actions(child)))
    else:
        await _send(child, other)
    after_other = await _listed(host, child.session_id)
    await _send(
        child,
        _message(
            "main",
            sender=_from(_PARENT),
            hops=3,
            delivery="queue" if answer == "queued" else "start_turn",
        ),
    )
    answered = await _listed(host, child.session_id)

    # Assert
    assert after_other.awaiting_answer
    assert not answered.awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_session_stops_waiting_for_an_answer_once_the_user_writes(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose question went back to its
        starter.
    *Do*: The user writes to it.
    *Assert*: No longer listed as waiting for an answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    # Do
    await _send(child, _message("Use main"))

    # Assert
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("peers", "sent_to"),
    [
        (
            lambda: _Peers(
                refusal=SessionPeerError("no such session"), status="archived"
            ),
            [_PARENT],
        ),
        (lambda: _Peers(session_peers=False), []),
    ],
    ids=["starter_archived", "client_carries_no_replies"],
)
async def test_a_question_that_cannot_reach_its_starter_waits_for_nothing(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    peers: Callable[[], _Peers],
    sent_to: list[str],
) -> None:
    """*Prepare*: A started session asking its starter a question, the
        starter archived meanwhile, or the client unable to carry replies.
    *Do*: Its turn ends.
    *Assert*: The question does not reach the starter and the session is not
        listed as waiting for an answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    recorded = peers()
    host = _host(tmp_path, recorded, waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")

    # Do
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    # Assert
    assert [send.target_session_id for send in recorded.sends] == sent_to
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_session_the_user_writes_to_while_its_question_waits_to_go_is_not_waiting(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A started session whose question is about to go back to
        its starter, the reply waiting for the session to settle.
    *Do*: The user writes to it meanwhile.
    *Assert*: Once the question went out, it is not listed as waiting for
        an answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")
    settling = asyncio.Event()
    settle = _unified_harness_backend_adapter.settled

    async def slow_settled(route: Any) -> None:
        await settling.wait()
        await settle(route)

    monkeypatch.setattr(_unified_harness_backend_adapter, "settled", slow_settled)
    woken = await child.enqueue_turn(
        _message("Go on", sender=_from("other-1"), hops=1).model_copy(
            update={"session_id": child.session_id}
        )
    )
    if woken.after_response is not None:
        woken.after_response()
    await _until(lambda: child._metadata.awaiting_answer_from == _PARENT)

    # Do
    user = await child.enqueue_turn(
        _message("Use main").model_copy(update={"session_id": child.session_id})
    )
    if user.after_response is not None:
        user.after_response()
    settling.set()
    await _settled(child)

    # Assert
    [reply] = [send for send in peers.sends if send.target_session_id == _PARENT]
    assert reply.awaiting_answer
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_user_message_that_fails_to_queue_leaves_the_session_waiting(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose question went back to its
        starter.
    *Do*: The user writes to it, and the message fails to queue.
    *Assert*: Still listed as waiting for an answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    async def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("queue failed")

    child._session.enqueue_turn = failing

    # Do
    with contextlib.suppress(Exception):
        await child.enqueue_turn(
            _message("Use main").model_copy(update={"session_id": child.session_id})
        )

    # Assert
    assert (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_session_whose_user_wrote_before_its_question_went_is_not_waiting(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn asked its starter a
        question and waits.
    *Do*: The user writes to it, joining that turn, which then ends.
    *Assert*: The question still goes out, but the session is not listed
        as waiting for an answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")

    # Do
    await _send(child, _message("Use main"))

    # Assert
    [reply] = [send for send in peers.sends if send.target_session_id == _PARENT]
    assert reply.awaiting_answer
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_an_answer_sent_again_after_a_restart_still_ends_the_wait(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session waiting for its starter's answer, whose
        answer is already in its history, the record of that delivery lost
        as a restart loses it.
    *Do*: The starter sends the same answer again.
    *Assert*: No longer listed as waiting for an answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))
    answer = _message("main", sender=_from(_PARENT), hops=3)
    await _send(child, answer)
    await child._set_awaiting_answer_from(_PARENT)
    child._session_messages_delivered.clear()

    # Do
    await _send(child, answer)

    # Assert
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_question_the_user_wrote_after_does_not_wait_once_resent(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose ended turn asked its starter a
        question, the user writing to it before the app stopped with the
        reply still unsent.
    *Do*: A new host resumes it, which sends the question.
    *Assert*: Not listed as waiting for an answer.
    """
    # Prepare
    _answers(respx_mock, "Two ways to fix it.")
    host = _host(tmp_path, _Peers())
    child = await _start_child(host)
    child._reply_when_turn_ends = lambda _turn, **_kwargs: None
    await child._session._wait_for_pending_turns()
    [owed] = child._owed_replies()
    await child.request_answer(owed.turn_id, None, "Patch or revert?")
    await _send(child, _message("Use main"))
    session_id = child.session_id
    await host.shutdown()

    # Do
    peers = _Peers()
    host = _host(tmp_path, peers)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await _until(lambda: len(peers.sends) == 1)
    await _replies_sent(resumed)

    # Assert
    assert peers.sends[0].awaiting_answer
    assert not (await _listed(host, session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_message_from_the_asked_session_before_the_question_went_keeps_the_wait(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn asked its starter a
        question and still runs.
    *Do*: The starter writes to it before the turn ends, then the turn ends.
    *Assert*: Once the question went out, the session is listed as waiting
        for its answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")

    # Do
    await _send(child, _message("Status?", sender=_from(_PARENT), hops=3))

    # Assert
    [reply] = [send for send in peers.sends if send.target_session_id == _PARENT]
    assert reply.awaiting_answer
    assert (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


class _AnsweringPeers(_Peers):
    """Delivers the starter's answer to a question before the send returns,
    as a starter whose turn answers at once can.
    """

    def __init__(self) -> None:
        super().__init__()
        self.child: Any = None

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        if params.awaiting_answer and self.child is not None:
            answer = await self.child.enqueue_turn(
                _message("main", sender=_from(_PARENT), hops=3).model_copy(
                    update={"session_id": self.child.session_id}
                )
            )
            if answer.after_response is not None:
                answer.after_response()
        return await super().send_to_peer_session(params)


@pytest.mark.asyncio
async def test_an_answer_landing_before_its_question_is_marked_sent_ends_the_wait(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose question goes back to its starter,
        which answers before the send returns.
    *Do*: Its turn ends.
    *Assert*: Not listed as waiting for an answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _AnsweringPeers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    peers.child = child
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")

    # Do
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    # Assert
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


def test_a_question_goes_first_without_cutting_a_long_reply() -> None:
    """*Prepare*: A turn's final answer longer than a message a model sends.
    *Do*: Its reply asks a question.
    *Assert*: The question comes first and the answer goes whole.
    """
    # Prepare
    answer = "x" * 10_000

    # Do
    asked = _session_reply.with_question("Which branch?", answer)

    # Assert
    assert asked == f"Which branch?\n\n{answer}"


@pytest.mark.asyncio
async def test_a_user_message_queued_before_the_question_ends_the_wait_once_it_runs(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn is busy thinking, the
        user's message queued behind it.
    *Do*: The turn asks its starter a question and ends, then the queued
        message runs.
    *Assert*: The question goes out, and the session is not listed as
        waiting for an answer.
    """
    # Prepare
    thinking = asyncio.Event()
    first = True

    async def answer(_request: httpx.Request) -> httpx.Response:
        nonlocal first
        if first:
            first = False
            await thinking.wait()
        chunk = mistral_completion("Thanks.")
        chunk["object"] = "chat.completion.chunk"
        [choice] = chunk["choices"]
        choice["delta"] = {"role": "assistant", "content": "Thanks."}
        del choice["message"]
        return httpx.Response(
            200,
            content=b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]",
            headers={"Content-Type": "text/event-stream"},
        )

    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=answer
    )
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await _until(lambda: child._session.active_turn_id is not None)
    queued = await child.enqueue_turn(
        _message("Use main").model_copy(update={"session_id": child.session_id})
    )
    if queued.after_response is not None:
        queued.after_response()

    # Do
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")
    thinking.set()
    await _until(lambda: len(peers.sends) == 1)
    await _settled(child)

    # Assert
    assert peers.sends[0].awaiting_answer
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_a_bot_thread_started_cannot_ask_it_with_request_answer(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session in a turn a bot thread's message started.
    *Do*: It calls `request_answer`.
    *Assert*: Refused, pointing at `send_to_session`, and its reply asks
        nothing.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    session = (await host.start(SessionStartParams())).backend
    bot = "vibebot:vibe-bot--u1--default:local_c:1"
    started = await session.enqueue_turn(
        _message("Fix CI", sender=_from(bot), hops=1).model_copy(
            update={"session_id": session.session_id}
        )
    )
    if started.after_response is not None:
        started.after_response()
    await _until(lambda: "self.wait" in str(_open_actions(session)))

    # Do
    asked = await _call_vibe_tool(host, session, "request_answer", question="Which?")

    # Assert
    assert isinstance(asked, RustToolFailedEvent)
    assert "send_to_session" in asked.result.error.message
    assert [reply.question for reply in session._owed_replies()] == [None]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_queued_answer_to_a_question_starts_the_next_turn(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An idle session whose question went back to its starter.
    *Do*: The starter answers with `delivery: "queue"`.
    *Assert*: The answer starts a turn, and the session no longer waits.
    """
    # Prepare
    requests = _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))
    before = len(requests)

    # Do
    await _send(
        child, _message("main", sender=_from(_PARENT), hops=3, delivery="queue")
    )

    # Assert
    assert len(requests) > before
    assert "main" in requests[-1]
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_question_from_a_turn_the_user_stopped_does_not_wait(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn asked its starter a
        question.
    *Do*: The user stops that turn.
    *Assert*: Its reply goes without the question and does not wait for an
        answer, and the session is not listed as waiting.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")

    # Do
    await child.interrupt_turn(
        TurnInterruptParams(
            session_id=child.session_id, expected_turn_id=child._session.active_turn_id
        )
    )
    await _until(lambda: len(peers.sends) == 1)
    await _settled(child)

    # Assert
    [reply] = peers.sends
    assert not reply.awaiting_answer
    assert "Which branch?" not in reply.text
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_user_message_is_queued_even_if_ending_the_wait_fails_to_save(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session waiting for its starter's answer, whose
        metadata can no longer be written.
    *Do*: The user writes to it.
    *Assert*: The message is accepted.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    async def failing(_metadata: Any) -> Any:
        raise OSError("disk full")

    child._store_metadata_locked = failing

    # Do
    accepted = await child.enqueue_turn(
        _message("Use main").model_copy(update={"session_id": child.session_id})
    )
    if accepted.after_response is not None:
        accepted.after_response()

    # Assert
    assert accepted.response.queue_item_id is not None
    await host.shutdown()


@pytest.mark.asyncio
async def test_an_answer_ends_the_wait_even_if_its_question_failed_to_settle(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose question went back to its starter,
        the record that it went failing to save.
    *Do*: The starter answers.
    *Assert*: The session no longer waits for an answer.
    """
    # Prepare
    _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    child = await _owing_turn(host, "task")
    await _call_vibe_tool(host, child, "request_answer", question="Which branch?")

    async def failing(_reply: Any) -> None:
        raise OSError("disk full")

    child._settle_owed_reply = failing
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))

    # Do
    await _send(child, _message("main", sender=_from(_PARENT), hops=3))

    # Assert
    assert not (await _listed(host, child.session_id)).awaiting_answer
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("starter", "told_to_ask"),
    [(_PARENT, True), ("vibebot:vibe-bot--u1--default:local_c:1", False)],
    ids=["session", "bot_thread"],
)
async def test_a_handed_task_points_to_request_answer_only_when_it_reaches_the_starter(
    tmp_path: Path, respx_mock: respx.MockRouter, starter: str, told_to_ask: bool
) -> None:
    """*Prepare*: A session another session, or a bot thread, starts.
    *Do*: Its task's turn runs.
    *Assert*: Its task tells it to ask with `request_answer` only when the
        starter is a session: a bot thread is asked with `send_to_session`.
    """
    # Prepare
    requests = _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    child = (
        await host.start(
            SessionStartParams(
                started_by_session_id=starter,
                first_turn=SessionStartTurn(message=[TextContentBlock(text="Fix")]),
                hops=2,
            )
        )
    ).backend

    # Do
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id, message=[TextContentBlock(text="Fix")]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _until(lambda: bool(requests))

    # Assert
    block = (
        requests[0].split("<started_by_session", 1)[1].split("started_by_session>")[0]
    )
    assert ("request_answer" in block) is told_to_ask
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_titled_start_tells_the_model_its_title_and_hides_it_from_history(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session started with a title and a first turn.
    *Do*: Run the turn against the real harness, then read history and listing.
    *Assert*: The model request includes ``<session_title>``, while public
        history and the session preview show only the prompt.
    """
    requests = _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    child = (
        await host.start(
            SessionStartParams(
                title="Fix flaky CI",
                first_turn=SessionStartTurn(
                    message=[TextContentBlock(text="Check logs")]
                ),
            )
        )
    ).backend

    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id, message=[TextContentBlock(text="Check logs")]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _until(lambda: bool(requests))

    read = await child.read(SessionReadParams(session_id=child.session_id))
    listed = await _listed(host, child.session_id)

    assert '<session_title title=\\"Fix flaky CI\\">' in requests[0]
    user_entries = [
        entry
        for entry in (read.state.history or [])
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert len(user_entries) == 1
    assert user_entries[0].content == [TextContentBlock(text="Check logs")]
    assert listed.preview == "Check logs"
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_titled_start_with_queued_first_turn_tells_the_model_once(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session started with a title and no ``first_turn``.
    *Do*: Send its first turn through ``enqueue_turn``, let it finish, then
        send a second turn through ``start_turn``.
    *Assert*: Turn 1 carries ``<session_title>`` to the model while public
        history and preview hide it, and turn 2 does not repeat it.
    """
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.content.decode())
        return httpx.Response(200, json=mistral_completion("done"))

    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=respond
    )
    host = _host(tmp_path, _Peers(), waits=False)
    child = (await host.start(SessionStartParams(title="Queued title"))).backend

    queued = await child.enqueue_turn(
        TurnEnqueueParams(
            session_id=child.session_id,
            entries=[
                TurnUserInputEntry(
                    entry_id="e-1",
                    content=[SessionTextContentBlock(text="First queued")],
                )
            ],
        )
    )
    if queued.after_response is not None:
        queued.after_response()
    await _until(lambda: len(requests) >= 1 and child._session.active_turn_id is None)

    second = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id, message=[TextContentBlock(text="Second turn")]
        )
    )
    if second.after_response is not None:
        second.after_response()
    await _until(lambda: len(requests) >= 2)

    read = await child.read(SessionReadParams(session_id=child.session_id))
    listed = await _listed(host, child.session_id)

    assert '<session_title title=\\"Queued title\\">' in requests[0]
    assert requests[1].count('<session_title title=\\"Queued title\\">') == 1
    user_entries = [
        entry
        for entry in (read.state.history or [])
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert user_entries[0].content == [TextContentBlock(text="First queued")]
    assert listed.preview == "First queued"
    await host.shutdown()


async def _listed(host: Any, session_id: str) -> Any:
    listed = await host.list(SessionListParams())
    return next(session for session in listed.items if session.id == session_id)


@pytest.mark.asyncio
async def test_a_reply_owed_when_the_app_stops_is_sent_once_the_turn_ends(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session that owes its starter a reply when the
        app stops: the host goes down with the reply still unsent.
    *Do*: A new host lists the sessions owing a reply, then resumes it.
    *Assert*: Asked for the sessions owing a reply, the listing names it, so
        a client knows to resume it; once resumed it sends the reply, once,
        and no longer owes it.
    """
    # Prepare
    _answers(respx_mock, "Found one about a cat.")
    stopped = _Peers()
    host = _host(tmp_path, stopped)
    child = await _start_child(host)
    child._reply_when_turn_ends = lambda _turn, **_kwargs: None
    await child._session._wait_for_pending_turns()
    session_id = child.session_id
    await host.shutdown()
    assert stopped.sends == []

    # Do
    peers = _Peers()
    host = _host(tmp_path, peers)
    listed = await host.list(SessionListParams(owes_reply=True))
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await _until(lambda: len(peers.sends) == 1)
    await _replies_sent(resumed)
    relisted = await host.list(SessionListParams(owes_reply=True))

    # Assert
    assert [session.id for session in listed.items] == [session_id]
    [reply] = peers.sends
    assert reply.target_session_id == _PARENT
    assert reply.text == "Found one about a cat."
    assert relisted.items == []
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_the_client_could_not_take_is_sent_again(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A client that refuses the first reply, as when it is busy.
    *Do*: A started session's task ends.
    *Assert*: It sends the reply again shortly, and owes nothing once taken.
    """
    # Prepare
    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    peers = _Peers()
    send = peers.send_to_peer_session
    refused: list[str] = []

    async def busy_once(params: SessionPeerSendParams) -> SessionPeerSendResponse:
        if not refused:
            refused.append(params.text)
            raise SessionPeerError("The session is busy. Try again.")
        return await send(params)

    peers.send_to_peer_session = busy_once  # type: ignore[method-assign]
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    await _settled(child)

    # Assert
    assert refused == ["Found one about a cat."]
    assert [reply.text for reply in peers.sends] == ["Found one about a cat."]
    assert child._owed_replies() == []
    await host.shutdown()


async def _dropped_reply_markers(backend: Any) -> list[dict[str, Any]]:
    read = await backend.read(SessionReadParams(session_id=backend.session_id))
    return [
        block
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.user_display_content
        for block in entry.user_display_content.content
        if block.get("type") == "vibe.session_reply_dropped"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "status", "reason"),
    [
        (SessionPeerError("Not taken here", final=True), "idle", "refused"),
        (SessionPeerError("This session is unknown"), "archived", "archived"),
        (SessionPeerError("This session is unknown"), None, "gone"),
    ],
)
async def test_a_reply_that_cannot_land_leaves_one_notice_and_is_not_sent_again(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    refusal: SessionPeerError,
    status: PeerSessionStatus | None,
    reason: str,
) -> None:
    """*Prepare*: A host that refuses the reply for good, or a starter that is
        archived or gone.
    *Do*: A started session's task ends; then the app restarts and the
        session is resumed.
    *Assert*: The reply is sent once and owed no more, and the session's
        history holds one notice naming why, which the restart does not add
        again.
    """
    # Prepare
    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    peers = _Peers(refusal=refusal, status=status)
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    async with asyncio.timeout(_WAIT_SECONDS):
        await _settled(child)
    owed_after_drop = child._owed_replies()
    markers_after_drop = await _dropped_reply_markers(child)
    session_id = child.session_id
    await host.shutdown()
    host = _host(tmp_path, peers)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await _replies_sent(resumed)

    # Assert
    assert len(peers.sends) == 1
    assert owed_after_drop == []
    assert markers_after_drop == [
        {"type": "vibe.session_reply_dropped", "sessionId": _PARENT, "reason": reason}
    ]
    assert await _dropped_reply_markers(resumed) == markers_after_drop
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_its_client_holds_is_not_retried_and_stays_owed_for_the_next_open(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A host that cannot take the reply from this client now, and
        will not until a later open (the starter belongs to another account).
    *Do*: A started session's task ends; then the app restarts and the session
        is resumed.
    *Assert*: The reply is sent once per open, not in a loop, stays owed and
        leaves no notice: it is not dropped.
    """
    # Prepare
    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    peers = _Peers(refusal=SessionPeerError("Not served here", hold=True))
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    async with asyncio.timeout(_WAIT_SECONDS):
        await _settled(child)
    await asyncio.sleep(0.1)
    sends_after_first_open = len(peers.sends)
    owed_after_first_open = child._owed_replies()
    markers_after_first_open = await _dropped_reply_markers(child)
    session_id = child.session_id
    await host.shutdown()
    host = _host(tmp_path, peers)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    async with asyncio.timeout(_WAIT_SECONDS):
        await _replies_sent(resumed)

    # Assert
    assert sends_after_first_open == 1
    assert len(owed_after_first_open) == 1
    assert markers_after_first_open == []
    assert len(peers.sends) == 2
    assert len(resumed._owed_replies()) == 1
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_dropped_right_after_its_turn_waits_to_record_its_notice(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: The starter is archived; the Harness refuses the first
        notice because a turn holds the session.
    *Do*: A started session's task ends.
    *Assert*: The notice is recorded once, after that turn, without a
        warning, and only then does the session stop owing its reply, so a
        client holding it for the reply keeps it until the notice is in.
    """
    # Prepare
    from mistralai_vibe_local_harness.vibe import HarnessTurnConflictError
    from mistralai_vibe_local_harness.vibe._session import UnifiedHarnessSessionBackend

    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    events: list[str] = []
    inject = UnifiedHarnessSessionBackend.inject_context

    async def busy_once(self: Any, params: Any) -> Any:
        if getattr(params, "user_display_content", None) is None:
            return await inject(self, params)
        if "conflict" not in events:
            events.append("conflict")
            raise HarnessTurnConflictError("turn-2")
        result = await inject(self, params)
        events.append("notice")
        return result

    publish = UnifiedHarnessBackendAdapter._publish_session_metadata

    def recording(self: Any, metadata: Any) -> None:
        if any(op.path == "/owesReply" and op.value is False for op in metadata.patch):
            events.append("owes_no_reply")
        publish(self, metadata)

    monkeypatch.setattr(UnifiedHarnessSessionBackend, "inject_context", busy_once)
    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_publish_session_metadata", recording
    )
    peers = _Peers(
        refusal=SessionPeerError("This session is unknown"), status="archived"
    )
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    async with asyncio.timeout(_WAIT_SECONDS):
        await _settled(child)

    # Assert
    assert events == ["conflict", "notice", "owes_no_reply"]
    assert len(await _dropped_reply_markers(child)) == 1
    assert "dropped reply" not in caplog.text
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_dropped_reply_whose_save_fails_after_its_notice_leaves_one_notice(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: The starter is archived; saving the session fails once
        right after the notice is in its history.
    *Do*: A started session's task ends.
    *Assert*: The notice is not written a second time.
    """
    # Prepare
    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    persist = UnifiedHarnessBackendAdapter._persist_session_metadata_after_promotion
    failed: list[bool] = []

    async def fails_once(self: Any, *, was_ephemeral: bool) -> None:
        if not failed and await _dropped_reply_markers(self):
            failed.append(True)
            raise OSError("disk full")
        await persist(self, was_ephemeral=was_ephemeral)

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter,
        "_persist_session_metadata_after_promotion",
        fails_once,
    )
    peers = _Peers(
        refusal=SessionPeerError("This session is unknown"), status="archived"
    )
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    async with asyncio.timeout(_WAIT_SECONDS):
        await _settled(child)

    # Assert
    assert failed == [True]
    assert len(await _dropped_reply_markers(child)) == 1
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_with_turns", [False, True])
async def test_a_dropped_reply_notice_held_off_with_no_turn_backs_off(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    paused_with_turns: bool,
) -> None:
    """*Prepare*: The starter is archived; the Harness refuses the notice for
        a second with no turn running, as while the user's queue is paused,
        also when the paused queue still holds turns.
    *Do*: A started session's task ends.
    *Assert*: The notice gets in after a handful of tries, not one every
        poll.
    """
    # Prepare
    from mistralai_vibe_local_harness.vibe import HarnessTurnConflictError
    from mistralai_vibe_local_harness.vibe._session import UnifiedHarnessSessionBackend

    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    loop = asyncio.get_running_loop()
    refused_until: list[float] = []
    tries: list[float] = []
    polls: list[float] = []
    inject = UnifiedHarnessSessionBackend.inject_context

    async def held(self: Any, params: Any) -> Any:
        if getattr(params, "user_display_content", None) is None:
            return await inject(self, params)
        tries.append(loop.time())
        if not tries[1:]:
            refused_until.append(loop.time() + 1.0)
        if refused_until and loop.time() < refused_until[0]:
            raise HarnessTurnConflictError("held")
        return await inject(self, params)

    monkeypatch.setattr(UnifiedHarnessSessionBackend, "inject_context", held)
    if paused_with_turns:
        work = cast(Any, UnifiedHarnessSessionBackend.has_turn_work)
        queue = cast(Any, UnifiedHarnessSessionBackend.turn_queue)

        def holding(self: Any) -> bool:
            if refused_until:
                polls.append(loop.time())
                return True
            return work.fget(self)

        def paused(self: Any) -> Any:
            state = queue.fget(self)
            return SimpleNamespace(paused=True) if refused_until else state

        monkeypatch.setattr(
            UnifiedHarnessSessionBackend, "has_turn_work", property(holding)
        )
        monkeypatch.setattr(
            UnifiedHarnessSessionBackend, "turn_queue", property(paused)
        )
    peers = _Peers(
        refusal=SessionPeerError("This session is unknown"), status="archived"
    )
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    async with asyncio.timeout(_WAIT_SECONDS):
        await _until(lambda: bool(refused_until) and loop.time() > refused_until[0])
        refused_until.clear()
        await _settled(child)

    # Assert
    assert len(await _dropped_reply_markers(child)) == 1
    assert len(tries) <= 8
    assert len(polls) <= 8
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_dropped_reply_notice_holds_back_no_other_reply_nor_a_later_one(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A turn that owes replies to its archived starter and to
        another session; the Harness holds the notice off a moment, during
        which the session comes to owe a reply for a later turn.
    *Do*: Send the turn's replies.
    *Assert*: The other session gets its reply before the notice is in, and
        the session is not announced as owing nothing while the later reply
        is still owed.
    """
    # Prepare
    from mistralai_vibe_local_harness.vibe import HarnessTurnConflictError
    from mistralai_vibe_local_harness.vibe._session import UnifiedHarnessSessionBackend

    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    events: list[str] = []
    holder: dict[str, Any] = {}
    inject = UnifiedHarnessSessionBackend.inject_context

    async def held_once(self: Any, params: Any) -> Any:
        if getattr(params, "user_display_content", None) is None:
            return await inject(self, params)
        if "held" not in events:
            events.append("held")
            await holder["child"]._owe_reply("later-1", "turn-later", 1)
            raise HarnessTurnConflictError("turn-2")
        result = await inject(self, params)
        events.append("notice")
        return result

    publish = UnifiedHarnessBackendAdapter._publish_session_metadata

    def recording(self: Any, metadata: Any) -> None:
        if any(op.path == "/owesReply" and op.value is False for op in metadata.patch):
            events.append("owes_no_reply")
        publish(self, metadata)

    monkeypatch.setattr(UnifiedHarnessSessionBackend, "inject_context", held_once)
    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_publish_session_metadata", recording
    )
    peers = _Peers(status="archived")
    send = peers.send_to_peer_session

    async def parent_archived(params: SessionPeerSendParams) -> SessionPeerSendResponse:
        if params.target_session_id == _PARENT:
            raise SessionPeerError("This session is unknown")
        events.append(f"sent:{params.target_session_id}")
        return await send(params)

    peers.send_to_peer_session = parent_archived  # type: ignore[method-assign]
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    holder["child"] = child
    child._reply_when_turn_ends = lambda _turn: None
    await child._session._wait_for_pending_turns()
    [owed] = child._owed_replies()
    await child._owe_reply("other-1", owed.turn_id, 1)
    read = await child.read(SessionReadParams(session_id=child.session_id))

    # Do
    child._send_replies_owed_for(owed.turn_id, read.state.turns[-1])
    async with asyncio.timeout(_WAIT_SECONDS):
        await _replies_sent(child)

    # Assert
    assert events == ["sent:other-1", "held", "notice"]
    assert [reply.to_session_id for reply in child._owed_replies()] == ["later-1"]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_dropped_reply_notice_survives_another_reply_failing_to_settle(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A turn that owes replies to its archived starter and to
        another session, whose reply cannot be settled once sent.
    *Do*: Send the turn's replies.
    *Assert*: The dropped reply's notice is still recorded, and nothing is
        left counted as pending that would keep the session owing forever.
    """
    # Prepare
    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    settle = UnifiedHarnessBackendAdapter._settle_owed_reply

    async def failing_for_other(self: Any, owed: OwedReply) -> None:
        if owed.to_session_id == "other-1":
            raise OSError("disk full")
        await settle(self, owed)

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_settle_owed_reply", failing_for_other
    )
    peers = _Peers(status="archived")
    send = peers.send_to_peer_session

    async def parent_archived(params: SessionPeerSendParams) -> SessionPeerSendResponse:
        if params.target_session_id == _PARENT:
            raise SessionPeerError("This session is unknown")
        return await send(params)

    peers.send_to_peer_session = parent_archived  # type: ignore[method-assign]
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    child._reply_when_turn_ends = lambda _turn: None
    await child._session._wait_for_pending_turns()
    [owed] = child._owed_replies()
    await child._owe_reply("other-1", owed.turn_id, 1)
    read = await child.read(SessionReadParams(session_id=child.session_id))

    # Do
    child._send_replies_owed_for(owed.turn_id, read.state.turns[-1])
    async with asyncio.timeout(_WAIT_SECONDS):
        await _replies_sent(child)

    # Assert
    assert len(await _dropped_reply_markers(child)) == 1
    assert child._dropped_reply_notices_pending == 0
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "named"), [("Fix CI", f'"Fix CI" ({_PARENT})'), (None, f"({_PARENT})")]
)
async def test_a_dropped_reply_notice_names_the_starter_by_its_title_when_known(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    title: str | None,
    named: str,
) -> None:
    """*Prepare*: An archived starter, listed with or without a title.
    *Do*: A started session's task ends.
    *Assert*: The notice tells the model the starter's id, with its title
        when it has one; the display block keeps the id.
    """
    # Prepare
    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    peers = _Peers(
        refusal=SessionPeerError("This session is unknown"),
        status="archived",
        title=title,
    )
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    async with asyncio.timeout(_WAIT_SECONDS):
        await _settled(child)

    # Assert
    read = await child.read(SessionReadParams(session_id=child.session_id))
    [notice] = [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry)
        and entry.user_display_content is not None
        and any(
            block.get("type") == "vibe.session_reply_dropped"
            for block in entry.user_display_content.content
        )
    ]
    text = " ".join(
        block["text"]
        for block in notice.model_dump(mode="json")["content"]
        if block["type"] == "text"
    )
    assert named in text
    assert await _dropped_reply_markers(child) == [
        {
            "type": "vibe.session_reply_dropped",
            "sessionId": _PARENT,
            "reason": "archived",
        }
    ]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_dropped_reply_notice_gets_in_between_queued_turns(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: The starter is archived; when the notice is first tried, a
        turn runs with more queued behind it, and the Harness refuses the
        notice while any turn runs.
    *Do*: A started session's task ends.
    *Assert*: The notice gets in when the running turn ends, before the
        queued ones are done.
    """
    # Prepare
    from mistralai_vibe_local_harness.vibe import HarnessTurnConflictError
    from mistralai_vibe_local_harness.vibe._session import UnifiedHarnessSessionBackend

    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    loop = asyncio.get_running_loop()
    began: list[float] = []
    recorded: list[float] = []

    def turn_now() -> str | None:
        """Turn 1 for 0.3 s, a gap of 0.2 s, then turn 2 for 3 s."""
        if not began:
            return None
        elapsed = loop.time() - began[0]
        if elapsed < 0.3:
            return "turn-queued-1"
        if elapsed < 0.5:
            return None
        return "turn-queued-2" if elapsed < 3.5 else None

    inject = UnifiedHarnessSessionBackend.inject_context

    async def refused_while_a_turn_runs(self: Any, params: Any) -> Any:
        if getattr(params, "user_display_content", None) is None:
            return await inject(self, params)
        if not began:
            began.append(loop.time())
        if turn_now() is not None:
            raise HarnessTurnConflictError(str(turn_now()))
        result = await inject(self, params)
        recorded.append(loop.time() - began[0])
        return result

    active = cast(Any, UnifiedHarnessSessionBackend.active_turn_id)
    work = cast(Any, UnifiedHarnessSessionBackend.has_turn_work)

    def active_turn(self: Any) -> str | None:
        return turn_now() if began else active.fget(self)

    def queued_work(self: Any) -> bool:
        if began and loop.time() - began[0] < 3.5:
            return True
        return work.fget(self)

    monkeypatch.setattr(
        UnifiedHarnessSessionBackend, "inject_context", refused_while_a_turn_runs
    )
    monkeypatch.setattr(
        UnifiedHarnessSessionBackend, "active_turn_id", property(active_turn)
    )
    monkeypatch.setattr(
        UnifiedHarnessSessionBackend, "has_turn_work", property(queued_work)
    )
    peers = _Peers(
        refusal=SessionPeerError("This session is unknown"), status="archived"
    )
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    async with asyncio.timeout(_WAIT_SECONDS):
        await _until(lambda: bool(recorded))

    # Assert
    [at] = recorded
    assert 0.3 <= at < 0.5
    await _replies_sent(child)
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_still_owed_after_a_later_turn_reports_its_own_turn(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A started session whose task's turn failed, its reply
        refused by the client every time, after which the user ran another
        turn in it.
    *Do*: The app restarts, and the client resumes the session.
    *Assert*: The reply reports how the task's turn ended, not the user's
        later one.
    """
    # Prepare
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    model = respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(400, json={"message": "Bad request"})
    )

    class _Refusing(_Peers):
        async def send_to_peer_session(
            self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
        ) -> SessionPeerSendResponse:
            raise SessionPeerError("The session is busy. Try again.")

    host = _host(tmp_path, _Refusing())
    child = await _start_child(host, starter=_BOT_THREAD)
    await child._session._wait_for_pending_turns()
    await _until(lambda: all(r.text for r in child._owed_replies()))
    for reply in tuple(child._replies_in_flight.values()):
        reply.cancel()
    await _replies_sent(child)
    _answers(respx_mock, "Sure, here is a dog.")
    model.side_effect = None
    await _send_user_turn(child, "And a dog?")
    session_id = child.session_id
    await host.shutdown()

    # Do
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await _until(lambda: len(peers.sends) == 1)
    await _replies_sent(resumed)

    # Assert
    [reply] = peers.sends
    assert reply.text.startswith("Its turn failed")
    assert isinstance(reply, HostedSendParams)
    assert reply.reply_outcome == "failed"
    assert "dog" not in reply.text
    assert resumed._owed_replies() == []
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_saves_how_its_turn_ended_before_waiting_for_it_to_settle(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session still finishing its task's work after the
        turn ended.
    *Do*: The task's turn ends.
    *Assert*: The reply's text is saved with the session at once, so a
        restart during the wait still reports that turn.
    """
    # Prepare
    _answers(respx_mock, "Found one about a cat.")
    peers = _Peers()
    host = _host(tmp_path, peers)

    # Do
    child = await _start_child(host)
    child._finishing_turn = lambda: True
    await child._session._wait_for_pending_turns()
    await _until(lambda: all(r.text for r in child._owed_replies()))

    # Assert
    assert [(r.text, r.outcome) for r in child._owed_replies()] == [
        ("Found one about a cat.", "completed")
    ]
    assert peers.sends == []
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_message_joining_an_owed_turn_keeps_its_saved_reply_text(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn ended, its reply text
        saved and its send held back by a slow client.
    *Do*: Its starter's message joins that turn again, with a longer chain.
    *Assert*: The owed reply keeps its saved text and takes the longer chain.
    """
    # Prepare
    _answers(respx_mock, "Found one about a cat.")
    peers = _Peers()
    release = asyncio.Event()
    send = peers.send_to_peer_session

    async def slow_send(params: SessionPeerSendParams) -> SessionPeerSendResponse:
        await release.wait()
        return await send(params)

    peers.send_to_peer_session = slow_send  # type: ignore[method-assign]
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await child._session._wait_for_pending_turns()
    await _until(lambda: all(r.text for r in child._owed_replies()))
    [owed] = child._owed_replies()

    # Do
    await child._owe_reply(_PARENT, owed.turn_id, owed.hops + 3)

    # Assert
    [kept] = child._owed_replies()
    assert (kept.text, kept.outcome) == ("Found one about a cat.", "completed")
    assert kept.hops == owed.hops + 3
    release.set()
    await _settled(child)
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_whose_text_could_not_be_read_is_tried_again(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A started session whose first read of its ended turn fails.
    *Do*: Its task's turn ends.
    *Assert*: It reads the turn again shortly and sends the reply once.
    """
    # Prepare
    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    started = await host.start(
        SessionStartParams(
            started_by_session_id=_PARENT,
            first_turn=SessionStartTurn(
                message=[TextContentBlock(text="Find a funny article")]
            ),
            hops=2,
        )
    )
    child = started.backend
    read = child._final_message
    failed: list[str] = []

    async def fails_once(turn_id: str) -> str | None:
        if not failed:
            failed.append(turn_id)
            raise RuntimeError("history read failed")
        return await read(turn_id)

    child._final_message = fails_once

    # Do
    turn = await child.start_turn(
        TurnStartParams(
            session_id=child.session_id,
            message=[TextContentBlock(text="Find a funny article")],
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await child._session._wait_for_pending_turns()
    await _until(lambda: len(peers.sends) == 1)
    await _settled(child)

    # Assert
    assert len(failed) == 1
    assert [reply.text for reply in peers.sends] == ["Found one about a cat."]
    assert child._owed_replies() == []
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_owed_by_a_turn_still_running_at_open_waits_for_it_to_end(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn reads as still running
        when the session opens, though no turn is active yet.
    *Do*: The session delivers the replies it owes on open.
    *Assert*: It sends nothing for that turn and still owes its reply.
    """
    # Prepare
    _answers(respx_mock, "Found one about a cat.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    child._reply_when_turn_ends = lambda _turn, **_kwargs: None
    await child._session._wait_for_pending_turns()
    [owed] = child._owed_replies()
    read = child._session.read

    async def still_running(params: Any) -> Any:
        result = await read(params)
        latest = result.snapshot.state.latest_turn
        running = harness_session_protocol.InProgressPublicTurn(
            id=latest.id, session_id=latest.session_id, started_at=latest.started_at
        )
        state = result.snapshot.state.model_copy(update={"latest_turn": running})
        snapshot = result.snapshot.model_copy(update={"state": state})
        return result.model_copy(update={"snapshot": snapshot})

    child._session.read = still_running

    # Do
    await child._deliver_replies_owed_on_open()
    await _replies_sent(child)

    # Assert
    assert peers.sends == []
    assert [r.turn_id for r in child._owed_replies()] == [owed.turn_id]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_message_whose_response_is_never_sent_owes_no_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An idle started session.
    *Do*: Another session's message would start a turn, but its response is
        never sent, as when the app stops first.
    *Assert*: No turn runs, and the session owes no reply for it.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await _settled(child)

    # Do
    result = await child.enqueue_turn(
        _message("Find another", sender=_from("other-1"), hops=1).model_copy(
            update={"session_id": child.session_id}
        )
    )
    assert result.on_response_abandoned is not None
    result.on_response_abandoned()
    await _until(lambda: not child._owed_replies())
    await _settled(child)

    # Assert
    assert child._session.active_turn_id is None
    assert [send.target_session_id for send in peers.sends] == [_PARENT]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_already_running_keeps_its_reply_when_the_response_is_dropped(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An idle started session whose runtime runs a turn before
        answering, as one behind the Session API does.
    *Do*: Another session's message starts a turn there, and the response is
        never sent.
    *Assert*: The turn still replies to that session once it ends.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await _settled(child)
    start = child._commands.start_turn

    async def runs_before_answering(params: Any, **kwargs: Any) -> Any:
        result = await start(params, **kwargs)
        if result.after_response is not None:
            result.after_response()
        return replace(result, after_response=None, on_response_abandoned=None)

    child._commands.start_turn = runs_before_answering

    # Do
    result = await child.enqueue_turn(
        _message("Find another", sender=_from("other-1"), hops=1).model_copy(
            update={"session_id": child.session_id}
        )
    )
    if result.on_response_abandoned is not None:
        result.on_response_abandoned()
    await _until(lambda: len(peers.sends) == 2 and not child._owed_replies())

    # Assert
    assert [send.target_session_id for send in peers.sends] == [_PARENT, "other-1"]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_session_whose_owed_replies_cannot_be_read_at_open_still_sends_them(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A started session that owes a reply when the app stops.
    *Do*: A new host resumes it while the first read of its turns fails.
    *Assert*: The resume succeeds, and the reply still goes out once.
    """
    # Prepare
    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    _answers(respx_mock, "Found one about a cat.")
    host = _host(tmp_path, _Peers())
    child = await _start_child(host)
    child._reply_when_turn_ends = lambda _turn, **_kwargs: None
    await child._session._wait_for_pending_turns()
    session_id = child.session_id
    await host.shutdown()
    deliver = UnifiedHarnessBackendAdapter._deliver_replies_owed_on_open
    failed: list[str] = []

    async def fails_once(self: Any) -> None:
        if not failed:
            failed.append(self.session_id)
            raise RuntimeError("history read failed")
        await deliver(self)

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_deliver_replies_owed_on_open", fails_once
    )
    peers = _Peers()

    # Do
    host = _host(tmp_path, peers)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await _until(lambda: not resumed._owed_replies())

    # Assert
    assert failed == [session_id]
    assert [reply.text for reply in peers.sends] == ["Found one about a cat."]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_sent_again_after_a_crash_starts_no_second_turn(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A parent that took a reply, then a restart of its app.
    *Do*: The same reply arrives again, as when the child crashed after
        sending it and before saving that it had.
    *Assert*: The parent's model sees it once and runs no second turn.
    """
    # Prepare
    requests = _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    parent = await _waiting_turn(host)
    reply = _message("Found one about a cat.", sender=_from("child-1"), reply=True)
    await _send(parent, reply)
    seen = len(requests)
    session_id = parent.session_id
    await host.shutdown()

    # Do
    host = _host(tmp_path, _Peers(), waits=True)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await _send(resumed, reply)

    # Assert
    assert len(requests) == seen
    assert sum("Found one about a cat." in r for r in requests) == 1
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_reply_is_sent_once_even_when_its_turn_ends_twice(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session sending the reply its task's turn owes,
        the client slow to take it.
    *Do*: The finished turn is reported again meanwhile, as a later snapshot
        does when any of its fields changes, and again once it was sent.
    *Assert*: One reply.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    release = asyncio.Event()
    send = peers.send_to_peer_session

    async def slow_send(params: SessionPeerSendParams) -> SessionPeerSendResponse:
        await release.wait()
        return await send(params)

    peers.send_to_peer_session = slow_send  # type: ignore[method-assign]
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await child._session._wait_for_pending_turns()
    await _until(lambda: bool(child._replies_in_flight))
    read = await child.read(SessionReadParams(session_id=child.session_id))
    turn = read.state.turns[-1]

    # Do
    child._reply_when_turn_ends(turn)
    release.set()
    await _settled(child)
    child._reply_when_turn_ends(turn)
    await _settled(child)

    # Assert
    assert len(peers.sends) == 1
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_started_session_archives_at_once_after_its_reply(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose reply just reached its starter.
    *Do*: The starter archives it right away, requiring it idle.
    *Assert*: It is archived without waiting: the reply only goes out once
        the session is idle.
    """
    # Prepare
    _answers(respx_mock, "Done.")
    peers = _Peers()
    host = _host(tmp_path, peers)
    child = await _start_child(host)
    await peers.sent.wait()

    # Do
    loop = asyncio.get_running_loop()
    began = loop.time()
    archived = await host.archive(
        SessionArchiveParams(
            session_id=child.session_id, archived=True, require_idle=True
        )
    )

    # Assert
    assert archived.archived_at is not None
    assert loop.time() - began < 1.0
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_parent_waiting_on_a_session_it_started_stops_waiting_after_a_restart(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session blocked in `wait` for a session it started.
    *Do*: The app stops, the session resumes, and once its resumed turn
        ends, the reply arrives.
    *Assert*: The resumed turn ends without waiting for the wait's deadline,
        since the session it started is no subagent the restart carries on;
        the model reads the restart note, then the reply, never an error.
    """
    # Prepare
    requests = _waits_then_answers(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    parent = await _waiting_turn(host)
    session_id = parent.session_id

    # Do
    await host.shutdown()
    host = _host(tmp_path, _Peers(), waits=True)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await asyncio.wait_for(resumed._session.wait_for_recovered_turn(), timeout=5)
    reply = await resumed.enqueue_turn(
        _message(
            "Found one about a cat.", sender=_from("child-1"), reply=True
        ).model_copy(update={"session_id": resumed.session_id})
    )
    if reply.after_response is not None:
        reply.after_response()
    await _until(lambda: "Found one about a cat." in "".join(requests))

    # Assert
    seen = "".join(requests)
    assert "effect_recovery_failed" not in seen
    assert "The app restarted while you were working" in seen
    assert "Found one about a cat." in seen
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_queued_session_message_survives_an_app_server_restart(
    tmp_path: Path,
) -> None:
    """gabriel/vb-review on #81707: Vibebot's deferred send is queued into
    the local session (`delivery: "queue"`) and the workflow counts it
    delivered, so it must be in the saved session, not only in memory.
    """
    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(
            enabled=True, save_dir=str(tmp_path / "sessions")
        )
    )
    first_host = cast(Any, _harness_backend_host(config))
    backend = (await first_host.start(SessionStartParams())).backend
    session_id = backend.session_id

    await backend.enqueue_turn(
        TurnEnqueueParams(
            session_id=session_id,
            idempotency_key="fyi-1",
            entries=[
                TurnUserInputEntry(
                    entry_id="fyi-1",
                    content=[SessionTextContentBlock(text="FYI: CI is red")],
                )
            ],
            sender=SessionMessageSender(session_id="vibebot:bot:local_cb-1"),
            delivery="queue",
        )
    )
    await first_host.shutdown()
    second_host = _harness_backend_host(config)
    stored = await second_host.read(SessionReadParams(session_id=session_id))
    await second_host.shutdown()

    assert "FYI: CI is red" in stored.model_dump_json()


_UNLISTED_COMMAND = "vibe-test-tool --check"


_APPROVALS_BOT_THREAD = "vibebot:vibe-bot--u1--default:local_call-1"


async def _bot_task(host: Any, text: str = "Run the checks") -> Any:
    """A session a Vibebot thread started with a task, its turn running."""
    started = await host.start(
        SessionStartParams(
            started_by_session_id=_APPROVALS_BOT_THREAD,
            first_turn=SessionStartTurn(message=[TextContentBlock(text=text)]),
        )
    )
    backend = started.backend
    turn = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text=text)]
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    return backend


@pytest.mark.asyncio
async def test_an_approval_a_vibebot_threads_task_waits_on_reaches_the_bot_then_its_close(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session a Vibebot thread started with a task.
    *Do*: Its turn stops on an approval only the user can give, which the
        user then gives.
    *Assert*: The bot hears the approval once, with the call, then that it
        closed, so its inbox card can answer it and then close.
    """
    # Prepare
    _asks_approval(respx_mock, then="Checked.")
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)

    # Do
    child = await _bot_task(host)
    await _until(lambda: bool(peers.bot_approvals))
    await _approve(child)
    await _until(lambda: len(peers.bot_approvals) == 2)
    await _settled(child)

    # Assert
    opened, closed = peers.bot_approvals
    assert (opened.state, opened.starter_session_id, opened.session_id) == (
        "pending",
        _APPROVALS_BOT_THREAD,
        child.session_id,
    )
    assert opened.tool is not None and "bash" in opened.tool
    assert opened.arguments is not None
    assert _UNLISTED_COMMAND in json.dumps(opened.arguments)
    assert opened.turn_id is not None
    assert (closed.state, closed.callback_id) == ("settled", opened.callback_id)
    assert closed.starter_session_id == _APPROVALS_BOT_THREAD
    await host.shutdown()


@pytest.mark.asyncio
async def test_an_approval_of_a_task_another_session_gave_is_not_told_to_a_bot(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session a local session started with a task.
    *Do*: Its turn stops on an approval.
    *Assert*: No bot hears it: only a Vibebot thread's tasks go to an inbox.
    """
    # Prepare
    _asks_approval(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)

    # Do
    child = await _start_child(host)
    await _until(lambda: bool(child.open_callbacks()))
    await _replies_sent(child)

    # Assert
    assert peers.bot_approvals == []
    await host.shutdown()


@pytest.mark.asyncio
async def test_an_approval_whose_close_a_history_reset_hid_settles_after_it(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cursor on #87376: after a history reset (the follower lost the stream
    and read the session again) a close may never be reported. The approvals
    told to the bot that are no longer open settle, so their cards close; one
    still open stays.
    """
    # Prepare: the first approval is given, its close missed; the model then
    # asks again, so a second approval is open.
    _asks_approval(respx_mock, anew=True)
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    monkeypatch.setattr(
        _session_follower.SessionFollower,
        "report_callback_resolved",
        lambda _self, _raw, *_args, **_kwargs: None,
    )
    child = await _bot_task(host)
    await _until(lambda: bool(peers.bot_approvals))
    await _approve(child)
    await _until(lambda: len(peers.bot_approvals) == 2)

    # Do
    child._follower.report_history_reset()
    await _until(lambda: len(peers.bot_approvals) == 3)

    # Assert
    first, second, closed = peers.bot_approvals
    assert (first.state, second.state, closed.state) == (
        "pending",
        "pending",
        "settled",
    )
    assert closed.callback_id == first.callback_id != second.callback_id
    assert closed.starter_session_id == _APPROVALS_BOT_THREAD
    await _until(lambda: set(child._bot_approvals) == {second.callback_id})
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("catch_up", ["history_reset", "reopen"])
async def test_an_approval_whose_open_was_missed_reaches_the_bot_once_on_catch_up(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    catch_up: str,
) -> None:
    """Cursor on #87376: an approval that opened while the follower could not
    follow (a lost stream, or before it started) is never reported opened.
    A history reset, or the session's open, tells the bot of it, once.
    """
    # Prepare: the approval opens, its open missed.
    _asks_approval(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    monkeypatch.setattr(
        _session_follower.SessionFollower,
        "report_callback_opened",
        lambda _self, _raw, _roots: None,
    )
    child = await _bot_task(host)
    await _until(lambda: bool(child.open_callbacks()))
    assert peers.bot_approvals == []

    # Do: twice, so the second finds it told already.
    for _ in range(2):
        if catch_up == "history_reset":
            child._follower.report_history_reset()
        else:
            await child._deliver_replies_owed_on_open()
        await _until(lambda: bool(peers.bot_approvals))
        await _until(lambda: not child._bot_approval_recounts)
        await _until(lambda: all(t.done() for *_, t in child._bot_approvals.values()))

    # Assert
    [opened] = peers.bot_approvals
    [callback] = child.open_callbacks()
    assert (opened.state, opened.callback_id, opened.starter_session_id) == (
        "pending",
        callback.callback_id,
        _APPROVALS_BOT_THREAD,
    )
    await host.shutdown()


@pytest.mark.asyncio
async def test_an_approval_told_on_catch_up_then_answered_in_the_pane_settles(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cursor on #87376: an approval whose open the follower missed, told on
    a catch-up, closes its card when the user answers it in the session's
    pane, as one the follower saw open does.
    """
    # Prepare: the approval opens, its open missed, then a catch-up tells it.
    _asks_approval(respx_mock, then="Checked.")
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    monkeypatch.setattr(
        _session_follower.SessionFollower,
        "report_callback_opened",
        lambda _self, _raw, _roots: None,
    )
    child = await _bot_task(host)
    await _until(lambda: bool(child.open_callbacks()))
    child._follower.report_history_reset()
    await _until(lambda: bool(peers.bot_approvals))

    # Do
    await _approve(child)
    await _until(lambda: len(peers.bot_approvals) == 2)

    # Assert
    opened, closed = peers.bot_approvals
    assert (opened.state, closed.state) == ("pending", "settled")
    assert closed.callback_id == opened.callback_id
    await _settled(child)
    await host.shutdown()


@pytest.mark.asyncio
async def test_an_approval_the_follower_saw_before_the_bot_listened_is_told_on_catch_up(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cursor on #87376: as a session opens, the follower can report an
    approval opened before the consumer that tells the bot joins. A catch-up
    tells it, and the user's answer in the session's pane closes its card.
    """
    # Prepare: the follower reports the open; the bot's consumer misses it.
    _asks_approval(respx_mock, then="Checked.")
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    monkeypatch.setattr(
        _unified_harness_backend_adapter._OwedReplies,
        "callback_opened",
        lambda _self, _callback: None,
    )
    child = await _bot_task(host)
    await _until(lambda: bool(child.open_callbacks()))
    assert peers.bot_approvals == []

    # Do
    child._follower.report_history_reset()
    await _until(lambda: bool(peers.bot_approvals))
    await _approve(child)
    await _until(lambda: len(peers.bot_approvals) == 2)

    # Assert
    opened, closed = peers.bot_approvals
    assert (opened.state, closed.state) == ("pending", "settled")
    assert closed.callback_id == opened.callback_id
    await _settled(child)
    await host.shutdown()


@pytest.mark.asyncio
async def test_an_approval_whose_close_was_missed_is_forgotten_with_its_turn(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """polco on #87376: a callback whose close the follower missed (past its
    cap, or open before it started) must not stay remembered for good.
    """
    # Prepare
    _asks_approval(respx_mock, then="Checked.")
    peers = _Peers()
    monkeypatch.setattr(
        _session_follower.SessionFollower,
        "report_callback_resolved",
        lambda _self, _raw, *_args, **_kwargs: None,
    )
    host = _host(tmp_path, peers, asks=True)
    try:
        # Do
        child = await _bot_task(host)
        await _until(lambda: bool(peers.bot_approvals))
        await _approve(child)
        await _settled(child)

        # Assert
        assert [p.state for p in peers.bot_approvals] == ["pending"]
        assert child._bot_approvals == {} and child._bot_approvals_told == {}
    finally:
        await host.shutdown()


def _asks_approval(
    respx_mock: respx.MockRouter, then: str | None = None, *, anew: bool = False
) -> None:
    """The model runs a command no allowlist covers, so its turn waits on the
    user's approval; once it ran, it answers ``then``, if any. ``anew``: each
    call is a new one, with its own id and command.
    """
    calls = 0

    def answer(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        suffix = f" {calls}" if anew else ""
        tool_call = {
            "id": f"bash-{calls if anew else 1}",
            "index": 0,
            "type": "function",
            "function": {
                "name": "bash",
                "arguments": json.dumps({"command": _UNLISTED_COMMAND + suffix}),
            },
        }
        chunk = mistral_completion("")
        chunk["object"] = "chat.completion.chunk"
        [choice] = chunk["choices"]
        if then is not None and calls > 1:
            choice["delta"] = {"role": "assistant", "content": then}
            choice["finish_reason"] = "stop"
        else:
            choice["delta"] = {
                "role": "assistant",
                "content": "",
                "tool_calls": [tool_call],
            }
            choice["finish_reason"] = "tool_calls"
        del choice["message"]
        return httpx.Response(
            200,
            content=b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]",
            headers={"Content-Type": "text/event-stream"},
        )

    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=answer
    )


async def _approve(backend: Any) -> None:
    [callback] = backend.open_callbacks()
    await backend.respond_to_callback(
        CallbackResultParams(
            session_id=backend.session_id,
            result=CallbackResult(
                callback_id=callback.callback_id,
                output={"type": "approval", "decision": {"type": "approve"}},
            ),
        )
    )


@pytest.mark.asyncio
async def test_a_task_blocked_on_the_user_tells_its_starter_once(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session another one started with a task.
    *Do*: Its task's turn stops on an approval only the user can give.
    *Assert*: Its starter hears it once, for that turn, with what the user is
        asked; the turn still owes its reply.
    """
    # Prepare
    _asks_approval(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)

    # Do
    child = await _start_child(host)
    await _until(lambda: bool(peers.waits))
    await _replies_sent(child)

    # Assert
    [waiting] = peers.waits
    assert peers.sends == []
    assert waiting.target_session_id == _PARENT
    assert waiting.waiting.kind == "approval"
    assert waiting.waiting.summary == f"file_system.bash: {_UNLISTED_COMMAND}"
    assert waiting.hops == 3
    assert waiting.sender.session_id == child.session_id
    [owed] = child._owed_replies()
    assert owed.to_session_id == _PARENT
    assert waiting.turn_id == owed.turn_id
    await host.shutdown()


@pytest.mark.asyncio
async def test_each_approval_of_a_turn_tells_its_starter_with_its_tool(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn waits on the user's
        approval, and told its starter so.
    *Do*: The user approves it, and the turn waits on a second approval.
    *Assert*: The starter hears each, with its tool, under one key for the
        turn's approvals: a host decides which to tell, a session takes one.
    """
    # Prepare
    _asks_approval(respx_mock, anew=True)
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    child = await _start_child(host)
    await _until(lambda: bool(peers.waits))

    # Do
    await _approve(child)
    await _until(lambda: len(peers.waits) == 2)
    await _replies_sent(child)

    # Assert
    first, second = peers.waits
    assert [w.waiting.tool for w in peers.waits] == ["file_system.bash"] * 2
    assert first.turn_id == second.turn_id
    assert first.idempotency_key == second.idempotency_key
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_task_a_hosted_session_started_tells_it_it_waits_without_session_tools(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session a host's session started with a task, on a client
        without session tools.
    *Do*: Its task's turn stops on an approval only the user can give.
    *Assert*: Its starter still hears it, through its host's own link.
    """
    # Prepare
    _asks_approval(respx_mock)
    peers = _Peers(session_peers=False)
    host = _host(tmp_path, peers, asks=True)

    # Do
    child = await _start_child(host, starter=_BOT_THREAD)
    await _until(lambda: bool(peers.waits))
    await _replies_sent(child)

    # Assert
    [waiting] = peers.waits
    assert waiting.target_session_id == _BOT_THREAD
    assert waiting.waiting.kind == "approval"
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_message_joining_a_turn_already_told_it_waits_keeps_it_told(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn waits on the user's
        approval, and told its starter so.
    *Do*: A message from that starter joins the turn.
    *Assert*: The turn still counts as told: the starter is not told again.
    """
    # Prepare
    _asks_approval(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    child = await _start_child(host)
    await _until(lambda: bool(peers.waits))
    await _replies_sent(child)
    [owed] = child._owed_replies()

    # Do
    await child._owe_reply(_PARENT, owed.turn_id, owed.hops + 1)

    # Assert
    [joined] = child._owed_replies()
    assert joined.told_waiting is True
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_already_waiting_when_it_comes_to_owe_a_reply_tells_at_once(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A session whose turn waits on the user's approval and owes
        no reply yet.
    *Do*: The turn comes to owe a session a reply, as when the runtime ran it
        before its owed reply was saved.
    *Assert*: That session hears the turn waits, without a reopen.
    """
    # Prepare
    _asks_approval(respx_mock)
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    session = (await host.start(SessionStartParams())).backend
    turn = await session.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="Check the build")],
        )
    )
    if turn.after_response is not None:
        turn.after_response()
    await _until(lambda: bool(session.open_callbacks()))

    # Do
    await session._owe_reply(_PARENT, session._session.active_turn_id, 1)
    await _until(lambda: bool(peers.waits))
    await _replies_sent(session)

    # Assert
    [waiting] = peers.waits
    assert waiting.target_session_id == _PARENT
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_session_the_turn_comes_to_owe_while_its_wait_is_told_hears_it_too(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn waits on the user's
        approval, its starter slow to take the news.
    *Do*: Meanwhile the turn comes to owe another session a reply.
    *Assert*: Both sessions hear the turn waits, once each.
    """
    # Prepare
    _asks_approval(respx_mock)
    peers = _Peers()
    peers.hold_waits = asyncio.Event()
    host = _host(tmp_path, peers, asks=True)
    child = await _start_child(host)
    await _until(lambda: bool(child.open_callbacks()))
    [owed] = child._owed_replies()

    # Do
    await child._owe_reply("other-1", owed.turn_id, 1)
    peers.hold_waits.set()
    await _until(lambda: len(peers.waits) == 2)
    await _replies_sent(child)

    # Assert
    assert sorted(w.target_session_id for w in peers.waits) == ["other-1", _PARENT]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_wait_told_but_not_saved_still_reaches_every_session_owed(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn waits on the user's
        approval and owes two sessions a reply, its metadata no longer
        writable.
    *Do*: The turn's wait is told.
    *Assert*: Both sessions hear it.
    """
    # Prepare
    _asks_approval(respx_mock)
    peers = _Peers()
    peers.hold_waits = asyncio.Event()
    host = _host(tmp_path, peers, asks=True)
    child = await _start_child(host)
    await _until(lambda: bool(child.open_callbacks()))
    [owed] = child._owed_replies()
    await child._owe_reply("other-1", owed.turn_id, 1)

    async def failing(_metadata: Any) -> Any:
        raise OSError("disk full")

    child._store_metadata_locked = failing

    # Do
    peers.hold_waits.set()
    await _until(lambda: len(peers.waits) == 2)

    # Assert
    assert sorted(w.target_session_id for w in peers.waits) == ["other-1", _PARENT]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_task_still_blocked_after_a_restart_does_not_tell_its_starter_again(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn waits on the user's
        approval, and told its starter so; then the app stops.
    *Do*: A new host resumes it, the approval still waiting.
    *Assert*: Its starter hears nothing more.
    """
    # Prepare
    _asks_approval(respx_mock)
    first = _Peers()
    host = _host(tmp_path, first, asks=True)
    child = await _start_child(host)
    await _until(lambda: bool(first.waits))
    await _replies_sent(child)
    session_id = child.session_id
    await host.shutdown()

    # Do
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await _until(lambda: bool(resumed.open_callbacks()))
    await _replies_sent(resumed)

    # Assert
    assert peers.waits == []
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("the client went away"),
        SessionPeerError("lost before answering, so it may or may not have been sent"),
    ],
)
async def test_a_wait_that_could_not_be_told_is_told_once_the_session_reopens(
    tmp_path: Path, respx_mock: respx.MockRouter, failure: Exception
) -> None:
    """*Prepare*: A started session whose task's turn waits on the user's
        approval; telling its starter fails, then the app stops.
    *Do*: A new host resumes it, the approval still waiting.
    *Assert*: Its starter hears it then, once.
    """
    # Prepare
    _asks_approval(respx_mock)
    first = _Peers()
    first.wait_failures.append(failure)
    host = _host(tmp_path, first, asks=True)
    child = await _start_child(host)
    await _until(lambda: bool(child.open_callbacks()))
    await _replies_sent(child)
    session_id = child.session_id
    await host.shutdown()

    # Do
    peers = _Peers()
    host = _host(tmp_path, peers, asks=True)
    resumed = (await host.resume(SessionResumeParams(session_id=session_id))).backend
    await _until(lambda: bool(peers.waits))
    await _replies_sent(resumed)

    # Assert
    assert first.waits == []
    assert len(peers.waits) == 1
    await host.shutdown()


@pytest.mark.asyncio
async def test_the_reply_of_a_turn_answered_while_its_wait_is_told_comes_after_it(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: A started session whose task's turn waits on the user's
        approval, its starter slow to take the news.
    *Do*: The user approves meanwhile, and the turn ends with an answer.
    *Assert*: The starter hears the wait first, then the reply, never a wait
        after the turn's end.
    """
    # Prepare
    _asks_approval(respx_mock, then="Checked.")
    peers = _Peers()
    peers.hold_waits = asyncio.Event()
    host = _host(tmp_path, peers, asks=True)
    child = await _start_child(host)
    await _until(lambda: bool(child.open_callbacks()))

    # Do
    await _approve(child)
    await child._session._wait_for_pending_turns()
    await asyncio.sleep(0.2)
    peers.hold_waits.set()
    await _settled(child)

    # Assert
    assert peers.order == ["waiting", "Checked."]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_wait_whose_turn_ends_before_it_goes_out_is_not_told_yet_every_reply_goes(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """Bugbot on #86046.
    *Prepare*: A started session whose task's turn waits on the user's
        approval and owes two sessions a reply, its starter slow to take the
        news of the wait.
    *Do*: The user approves meanwhile, and the turn ends with an answer.
    *Assert*: The other session never hears of a wait that is over; both get
        the reply, after any wait told.
    """
    # Prepare
    _asks_approval(respx_mock, then="Checked.")
    peers = _Peers()
    peers.hold_waits = asyncio.Event()
    host = _host(tmp_path, peers, asks=True)
    child = await _start_child(host)
    await _until(lambda: bool(child.open_callbacks()))
    [owed] = child._owed_replies()
    await child._owe_reply("other-1", owed.turn_id, 1)

    # Do
    await _approve(child)
    await child._session._wait_for_pending_turns()
    await asyncio.sleep(0.2)
    peers.hold_waits.set()
    await _settled(child)

    # Assert
    assert [w.target_session_id for w in peers.waits] == [_PARENT]
    assert sorted(s.target_session_id for s in peers.sends) == ["other-1", _PARENT]
    assert peers.order == ["waiting", "Checked.", "Checked."]
    await host.shutdown()
