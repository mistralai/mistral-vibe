from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest

from vibe.app_server._host import HostRequestHandler
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_backend_port import SessionBackendHost
from vibe.app_server._session_hosts import NO_SESSION_HOSTS, SessionHosts
from vibe.app_server._session_spawn import SessionSpawnError
from vibe.app_server.protocol import (
    SESSION_SPAWN_METHOD,
    ClientAccount,
    ClientCapabilities,
    ClientInfo,
    InitializeParams,
    JsonRpcErrorResponse,
    JsonRpcSuccessResponse,
    ProtocolError,
    ProtocolErrorCode,
    SessionMessageSender,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
    SessionSpawnNewWorktree,
    SessionSpawnParams,
    SessionSpawnResponse,
    SessionWaitingForUser,
)
from vibe.app_server.server import AppServer, InitializationState
from vibe.app_server.transport import JsonRpcTransport, memory_transport_pair
from vibe.core.config.harness_files import HarnessFilesManager

_PARAMS = SessionSpawnParams(
    parent_session_id="parent-session",
    prompt="Fix the flaky test",
    title="Flaky test",
    checkout=SessionSpawnNewWorktree(),
    idempotency_key="call-1",
    model="devstral",
    reasoning_effort="high",
    approval_policy="ask",
)


def _attached_server(
    *,
    session_spawn: bool = True,
    session_peers: bool = False,
    session_peer_rename: bool = False,
    session_peer_pin: bool = False,
    process_services: ProcessServices,
    session_hosts: SessionHosts = NO_SESSION_HOSTS,
) -> tuple[AppServer, AsyncIterator[dict[str, Any]]]:
    client_transport, server_transport = memory_transport_pair()
    server = AppServer(
        server_transport,
        oidc_tenants=process_services.oidc_tenants,
        platform_credential_lenders=process_services.platform_credential_lenders,
        session_backend_host_factory=lambda _: cast(SessionBackendHost, object()),
        host_handler=HostRequestHandler(
            HarnessFilesManager(sources=("user", "project")),
            org_config=process_services.org_config,
            worktrees=process_services.worktrees,
            experiments=process_services.experiments,
            model_catalog=process_services.model_catalog,
            session_configs=process_services.session_configs,
        ),
        session_hosts=session_hosts,
    )
    # A session is attached and its client finished the handshake.
    server._client_capabilities = ClientCapabilities(
        session_spawn=session_spawn,
        session_peers=session_peers,
        session_peer_rename=session_peer_rename,
        session_peer_pin=session_peer_pin,
    )
    server._connection_attached = True
    return server, _messages(client_transport)


async def _messages(transport: JsonRpcTransport) -> AsyncIterator[dict[str, Any]]:
    async for message in transport.messages():
        yield message


async def _next(messages: AsyncIterator[dict[str, Any]]) -> dict[str, Any]:
    return await asyncio.wait_for(anext(messages), timeout=1)


@pytest.mark.asyncio
async def test_a_spawn_asks_the_client_and_returns_its_answer(
    process_services: ProcessServices,
) -> None:
    server, messages = _attached_server(process_services=process_services)

    spawning = asyncio.create_task(server.spawn_session(_PARAMS))
    request = await _next(messages)

    assert request["method"] == SESSION_SPAWN_METHOD
    assert request["params"] == {
        "parentSessionId": "parent-session",
        "prompt": "Fix the flaky test",
        "title": "Flaky test",
        "checkout": {"kind": "new_worktree"},
        "idempotencyKey": "call-1",
        "model": "devstral",
        "reasoningEffort": "high",
        "approvalPolicy": "ask",
    }
    await server._handle_response(
        JsonRpcSuccessResponse(
            id=request["id"],
            result={
                "sessionId": "spawned-1",
                "title": "Flaky test",
                "url": "/code/project/spawned-1",
            },
        )
    )
    assert await spawning == SessionSpawnResponse(
        session_id="spawned-1", title="Flaky test", url="/code/project/spawned-1"
    )
    assert server._client_requests == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attached", "sent"), [(True, {}), (False, {"attached": False})]
)
async def test_only_a_detached_spawn_tells_the_client_its_link(
    process_services: ProcessServices, attached: bool, sent: dict[str, bool]
) -> None:
    """A client that predates ``attached`` reads a missing one as attached."""
    server, messages = _attached_server(process_services=process_services)

    spawning = asyncio.create_task(
        server.spawn_session(_PARAMS.model_copy(update={"attached": attached}))
    )
    request = await _next(messages)

    assert {
        key: value for key, value in request["params"].items() if key == "attached"
    } == sent
    assert request["params"]["parentSessionId"] == "parent-session"
    spawning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await spawning


@pytest.mark.asyncio
async def test_a_client_refusal_fails_the_spawn_with_its_message(
    process_services: ProcessServices,
) -> None:
    server, messages = _attached_server(process_services=process_services)

    spawning = asyncio.create_task(server.spawn_session(_PARAMS))
    request = await _next(messages)
    await server._handle_response(
        JsonRpcErrorResponse(
            id=request["id"],
            error=ProtocolError(
                code=ProtocolErrorCode.INVALID_PARAMS,
                message="The project is not linked on this computer",
            ),
        )
    )

    with pytest.raises(SessionSpawnError, match="not linked on this computer"):
        await spawning


@pytest.mark.asyncio
async def test_a_malformed_answer_fails_the_spawn_not_the_connection(
    process_services: ProcessServices,
) -> None:
    server, messages = _attached_server(process_services=process_services)

    spawning = asyncio.create_task(server.spawn_session(_PARAMS))
    request = await _next(messages)
    await server._handle_response(
        JsonRpcSuccessResponse(id=request["id"], result={"unexpected": True})
    )

    with pytest.raises(SessionSpawnError, match="invalidly"):
        await spawning


@pytest.mark.asyncio
async def test_a_client_that_cannot_spawn_is_never_asked(
    process_services: ProcessServices,
) -> None:
    server, _ = _attached_server(session_spawn=False, process_services=process_services)

    with pytest.raises(SessionSpawnError, match="cannot start sessions"):
        await server.spawn_session(_PARAMS)
    assert server._client_requests == {}


@pytest.mark.asyncio
async def test_a_pending_spawn_fails_as_unknown_when_the_client_goes_away(
    process_services: ProcessServices,
) -> None:
    """The client may have created the session before it went away, so the
    model must not take the failure as "not started" and start it again.
    """
    server, messages = _attached_server(process_services=process_services)

    spawning = asyncio.create_task(server.spawn_session(_PARAMS))
    await _next(messages)
    server._abandon_client_requests("The client disconnected")

    with pytest.raises(SessionSpawnError, match="may or may not have started"):
        await spawning
    assert server._client_requests == {}


@pytest.mark.asyncio
async def test_a_cancelled_spawn_leaves_no_pending_request(
    process_services: ProcessServices,
) -> None:
    server, messages = _attached_server(process_services=process_services)

    spawning = asyncio.create_task(server.spawn_session(_PARAMS))
    await _next(messages)
    spawning.cancel()

    with pytest.raises(asyncio.CancelledError):
        await spawning
    assert server._client_requests == {}


@pytest.mark.asyncio
async def test_an_answer_after_the_tool_gave_up_is_dropped(
    process_services: ProcessServices,
) -> None:
    server, messages = _attached_server(process_services=process_services)
    spawning = asyncio.create_task(server.spawn_session(_PARAMS))
    request = await _next(messages)
    spawning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await spawning

    await server._handle_response(
        JsonRpcSuccessResponse(id=request["id"], result={"sessionId": "late"})
    )

    assert server._unanswered_client_requests == {}


_ALICE = ClientAccount(organization_id="org-1", workspace_id="ws-1", user_id="alice")
_BOB = ClientAccount(organization_id="org-1", workspace_id="ws-1", user_id="bob")


def _channel(
    open_sessions: OpenSessions,
    process_services: ProcessServices,
    *,
    attached: bool,
    account: ClientAccount = _ALICE,
    entrypoint: str = "desktop",
    any_parent: bool = True,
) -> tuple[AppServer, AsyncIterator[dict[str, Any]]]:
    server, messages = _attached_server(process_services=process_services)
    server._open_sessions = open_sessions
    server._client_info = ClientInfo(
        name="desktop",
        version="1",
        entrypoint=entrypoint,  # type: ignore[arg-type]
    )
    server._client_account = account
    server._client_capabilities = server._client_capabilities.model_copy(
        update={"session_spawn_any_parent": any_parent}
    )
    server._initialization = InitializationState.INITIALIZED
    server._connection_attached = attached
    open_sessions.add_channel(server)
    return server, messages


@pytest.mark.asyncio
async def test_a_session_no_client_holds_starts_one_through_its_owner_s_catalogue(
    process_services: ProcessServices,
) -> None:
    sessions = OpenSessions()
    parked, _ = _channel(sessions, process_services, attached=False)
    parked._closed = True
    catalogue, messages = _channel(sessions, process_services, attached=False)

    spawning = asyncio.create_task(parked.spawn_session(_PARAMS))
    request = await _next(messages)

    assert request["method"] == SESSION_SPAWN_METHOD
    assert request["params"]["parentSessionId"] == "parent-session"
    await catalogue._handle_response(
        JsonRpcSuccessResponse(id=request["id"], result={"sessionId": "spawned-1"})
    )
    assert await spawning == SessionSpawnResponse(session_id="spawned-1")
    assert catalogue._client_requests == {}


@pytest.mark.asyncio
async def test_a_loop_s_own_channel_asks_the_catalogue_not_itself(
    process_services: ProcessServices,
) -> None:
    sessions = OpenSessions()
    loop_channel, _ = _channel(sessions, process_services, attached=True)
    loop_channel._left_turn_session = "parent-session"
    _, messages = _channel(sessions, process_services, attached=False)

    spawning = asyncio.create_task(loop_channel.spawn_session(_PARAMS))
    request = await _next(messages)

    assert request["method"] == SESSION_SPAWN_METHOD
    assert loop_channel._client_requests == {}
    spawning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await spawning


@pytest.mark.asyncio
async def test_an_attached_session_still_asks_its_own_client(
    process_services: ProcessServices,
) -> None:
    sessions = OpenSessions()
    _channel(sessions, process_services, attached=False)
    attached, messages = _channel(sessions, process_services, attached=True)

    spawning = asyncio.create_task(attached.spawn_session(_PARAMS))
    request = await _next(messages)

    assert request["method"] == SESSION_SPAWN_METHOD
    spawning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await spawning


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other",
    [{"account": _BOB}, {"entrypoint": "cli"}, {"any_parent": False}],
    ids=["another account", "another entrypoint", "an older client"],
)
async def test_a_session_no_client_holds_never_asks_a_client_that_cannot_answer(
    process_services: ProcessServices, other: dict[str, Any]
) -> None:
    sessions = OpenSessions()
    parked, _ = _channel(sessions, process_services, attached=False)
    parked._closed = True
    elsewhere, _ = _channel(sessions, process_services, attached=False, **other)

    with pytest.raises(SessionSpawnError, match="not connected to this session"):
        await parked.spawn_session(_PARAMS)
    assert elsewhere._client_requests == {}


@pytest.mark.asyncio
async def test_a_routed_spawn_fails_as_unknown_when_the_catalogue_goes_away(
    process_services: ProcessServices,
) -> None:
    sessions = OpenSessions()
    parked, _ = _channel(sessions, process_services, attached=False)
    parked._closed = True
    catalogue, messages = _channel(sessions, process_services, attached=False)

    spawning = asyncio.create_task(parked.spawn_session(_PARAMS))
    await _next(messages)
    catalogue._abandon_client_requests("The client disconnected")

    with pytest.raises(SessionSpawnError, match="may or may not have started"):
        await spawning


@pytest.mark.asyncio
async def test_the_process_s_own_channels_never_offer_to_start_sessions(
    process_services: ProcessServices,
) -> None:
    sessions = OpenSessions()
    catalogue, _ = _channel(sessions, process_services, attached=False)
    asked: list[InitializeParams] = []

    async def request_on_own_channel(
        initialize: InitializeParams, *_: object
    ) -> dict[str, Any]:
        asked.append(initialize)
        return {}

    catalogue._left_turns = cast(Any, object())
    catalogue._open_left_turn_channel = cast(Any, object())
    catalogue._request_on_own_channel = request_on_own_channel

    owner = catalogue._left_turn_owner()
    open_request = catalogue._own_channel_request()
    assert owner is not None
    assert open_request is not None
    await open_request("session-1", "session/read", {})

    assert len(asked) == 1
    assert all(
        not params.capabilities.session_spawn_any_parent
        for params in [owner[3], *asked]
    )


def test_old_clients_do_not_advertise_peer_rename() -> None:
    assert not ClientCapabilities.model_validate({
        "sessionPeers": True
    }).session_peer_rename
    assert ClientCapabilities.model_validate({
        "sessionPeers": True,
        "sessionPeerRename": True,
    }).session_peer_rename


@pytest.mark.asyncio
async def test_a_wait_reaches_a_peer_as_a_report_that_starts_a_turn_owing_nothing(
    process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _ = _attached_server(session_peers=True, process_services=process_services)
    sent: list[SessionPeerSendParams] = []

    async def send(params: SessionPeerSendParams) -> SessionPeerSendResponse:
        sent.append(params)
        return SessionPeerSendResponse(
            session_id=params.target_session_id, queued=False
        )

    monkeypatch.setattr(server, "send_to_peer_session", send)

    await server.tell_peer_session_waiting(
        SessionPeerWaitingParams(
            target_session_id="other",
            sender=SessionMessageSender(session_id="me"),
            turn_id="turn-1",
            waiting=SessionWaitingForUser(kind="question", summary="Which base?"),
            hops=2,
            idempotency_key="k-1",
        )
    )

    [params] = sent
    assert (params.target_session_id, params.delivery, params.report) == (
        "other",
        "start_turn",
        True,
    )
    assert params.hops == 2 and params.idempotency_key == "k-1"
    assert "Which base?" in params.text and "question" in params.text
