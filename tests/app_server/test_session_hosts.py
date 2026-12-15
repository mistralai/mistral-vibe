"""A session whose starter or peer is not a local session reaches it through
that session's host.
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.app_server.test_session_spawn import _attached_server
from tests.app_server.test_unified_harness_backend_adapter import (
    _asks_the_user,
    _host_seeing_options,
)
from tests.conftest import build_test_vibe_config
from tests.stubs.app_server import FakeSessionBackendServices
from vibe.app_server import _runtime as runtime
from vibe.app_server._connection_protocol import ClientCapabilities
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._provided_tools import VibeProvidedTools
from vibe.app_server._session_hosts import HostedSendParams, SessionHosts
from vibe.app_server._session_peers import (
    PeerContext,
    SendToSessionArgs,
    SessionPeerError,
    run_send_to_session,
)
from vibe.app_server._session_reply import ReplyRoute, replies_to, send_reply
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
    UnifiedHarnessBackendHostAdapter,
    adapt_harness_host,
)
from vibe.app_server._vibe_bot import bot_sender_id
from vibe.app_server.protocol import (
    SessionMessageSender,
    SessionOptions,
    SessionPeerListParams,
    SessionPeerListResponse,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
    SessionStartParams,
    SessionWaitingForUser,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.types import OwedReply

_THREAD = "fake:thread-1"


class _FakeHost:
    max_reply_chars = 100

    def __init__(self) -> None:
        self.delivered: list[tuple[HostedSendParams, str | None]] = []
        self.waits: list[tuple[SessionPeerWaitingParams, str | None]] = []

    def owns(self, session_id: str) -> bool:
        return session_id.startswith("fake:")

    def hosted_start(
        self, params: SessionStartParams, config: VibeConfigSchema
    ) -> SessionStartParams:
        return params.model_copy(
            update={
                "agent_config": self.session_options(
                    params.agent_config.model_copy(
                        update={"approval_policy": "accept-edits"}
                    )
                )
            }
        )

    def session_options(self, options: SessionOptions) -> SessionOptions:
        return options.model_copy(
            update={"disabled_tools": [*options.disabled_tools, "ask_user_question"]}
        )

    async def deliver(
        self, params: HostedSendParams, *, instance: str | None
    ) -> SessionPeerSendResponse:
        self.delivered.append((params, instance))
        return SessionPeerSendResponse(
            session_id=params.target_session_id, queued=False
        )

    async def deliver_waiting(
        self, params: SessionPeerWaitingParams, *, instance: str | None
    ) -> None:
        self.waits.append((params, instance))


_HOSTS = SessionHosts((_FakeHost(),))


class _Peers:
    """A client that hosts no peers; sends to a host's sessions still land."""

    def __init__(self, *, refuse: bool = False) -> None:
        self.sends: list[SessionPeerSendParams] = []
        self._refuse = refuse

    def client_capabilities(self) -> ClientCapabilities:
        return ClientCapabilities(session_peers=False)

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        raise AssertionError("a host's peers are not this project's sessions")

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        self.sends.append(params)
        if self._refuse:
            raise SessionPeerError("no such thread", final=True)
        return SessionPeerSendResponse(
            session_id=params.target_session_id, queued=False
        )


async def _sender() -> SessionMessageSender:
    return SessionMessageSender(session_id="child-1")


async def _no_final(_turn_id: str) -> str | None:
    return None


def _route(peers: _Peers, hosts: SessionHosts = _HOSTS) -> ReplyRoute:
    return ReplyRoute(
        peers=cast(Any, peers),
        hosts=hosts,
        session_id="child-1",
        sender=_sender,
        busy=lambda: False,
        final_message=_no_final,
    )


def _peer(hosts: SessionHosts = _HOSTS) -> PeerContext:
    return PeerContext(
        hops_of=lambda _id: 0, hosts=hosts, starter_of=lambda _id: _THREAD
    )


@pytest.mark.asyncio
async def test_a_hosted_session_names_its_hosts_peers_which_its_host_resolves() -> None:
    peers = _Peers()

    await run_send_to_session(
        SendToSessionArgs(session_id="fix-login", message="Pushed?", delivery="queue"),
        session_id="child-1",
        invocation_id="call-1",
        peers=cast(Any, peers),
        peer=_peer(),
    )

    [send] = peers.sends
    assert isinstance(send, HostedSendParams)
    assert send.target_session_id == _THREAD and send.to == "fix-login"
    assert "to" not in send.model_dump(by_alias=True)


@pytest.mark.asyncio
async def test_a_hosted_session_naming_its_starter_messages_the_starter() -> None:
    peers = _Peers()

    await run_send_to_session(
        SendToSessionArgs(session_id=_THREAD, message="Which?", delivery="start_turn"),
        session_id="child-1",
        invocation_id="call-1",
        peers=cast(Any, peers),
        peer=_peer(),
    )

    [send] = peers.sends
    assert isinstance(send, HostedSendParams)
    assert send.target_session_id == _THREAD and send.to is None


@pytest.mark.asyncio
async def test_an_owed_reply_reaches_the_host_cut_to_its_size_with_its_turn() -> None:
    peers = _Peers()

    assert replies_to(cast(Any, peers), _THREAD, hosts=_HOSTS)
    assert not replies_to(cast(Any, peers), _THREAD, hosts=SessionHosts())
    sent = await send_reply(
        _route(peers), OwedReply(to_session_id=_THREAD, turn_id="turn-7"), "x" * 500
    )

    assert sent
    [send] = peers.sends
    assert isinstance(send, HostedSendParams)
    assert send.reply and send.reply_turn_id == "turn-7"
    assert len(send.text) == _FakeHost.max_reply_chars
    assert "replyTurnId" not in send.model_dump(by_alias=True)


@pytest.mark.asyncio
async def test_only_a_hosts_reply_carries_how_its_turn_ended() -> None:
    peers = _Peers()

    await send_reply(
        _route(peers),
        OwedReply(to_session_id=_THREAD, turn_id="turn-7", outcome="failed"),
        "boom",
    )

    [send] = peers.sends
    assert isinstance(send, HostedSendParams) and send.reply_outcome == "failed"
    assert "reply_outcome" not in SessionPeerSendParams.model_fields


@pytest.mark.asyncio
async def test_a_reply_the_host_refuses_is_dropped() -> None:
    peers = _Peers(refuse=True)

    sent = await send_reply(
        _route(peers), OwedReply(to_session_id=_THREAD, turn_id="turn-7"), "done"
    )

    assert sent and len(peers.sends) == 1


@pytest.mark.asyncio
async def test_a_session_a_host_starts_runs_its_hosts_options() -> None:
    config = build_test_vibe_config(default_approval_policy="auto-approve")
    host, seen = _host_seeing_options(config, session_hosts=_HOSTS)

    started = await cast(Any, host).start(
        SessionStartParams(
            agent_config=SessionOptions(approval_policy="auto-approve"),
            started_by_session_id=_THREAD,
        )
    )

    child = cast(Any, started.backend)
    assert child._context.agents.active_policy.name == "accept-edits"
    assert child._spawned_by is None and not _asks_the_user(seen)
    await cast(Any, host).shutdown()


@pytest.mark.asyncio
async def test_the_app_server_hands_a_hosts_sessions_their_sends(
    process_services: ProcessServices,
) -> None:
    fake = _FakeHost()
    server, _ = _attached_server(
        process_services=process_services, session_hosts=SessionHosts((fake,))
    )
    plain = SessionPeerSendParams(
        target_session_id=_THREAD,
        text="hi",
        idempotency_key="k",
        sender=SessionMessageSender(session_id="child-1"),
    )

    await server.send_to_peer_session(HostedSendParams.of(plain, to="fix-login"))
    await server.send_to_peer_session(plain)

    assert [(params.to, type(params)) for params, _ in fake.delivered] == [
        ("fix-login", HostedSendParams),
        (None, HostedSendParams),
    ]


@pytest.mark.asyncio
async def test_the_app_server_hands_a_hosts_session_the_wait_it_is_owed(
    process_services: ProcessServices,
) -> None:
    fake = _FakeHost()
    server, _ = _attached_server(
        process_services=process_services, session_hosts=SessionHosts((fake,))
    )
    waiting = SessionPeerWaitingParams(
        target_session_id=_THREAD,
        sender=SessionMessageSender(session_id="child-1"),
        turn_id="t-1",
        waiting=SessionWaitingForUser(kind="approval", summary="bash: make"),
        hops=1,
        idempotency_key="k",
    )

    server._client_instance = "desk-1"

    await server.tell_peer_session_waiting(waiting)

    assert fake.waits == [(waiting, "desk-1")]
    assert fake.delivered == []


@pytest.mark.asyncio
async def test_the_process_hosts_bot_sessions_on_every_layer(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Hosts are injected, so no layer depends on which modules were imported."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setattr(
        runtime,
        "create_experimental_harness_host",
        lambda *_args, **_kwargs: SimpleNamespace(
            harness_kind="unified", configure_hook_handlers=lambda _handlers: None
        ),
    )
    process = runtime.HarnessProcess(services=process_services)
    hosts = process_services.session_hosts

    backend_host = process.create_session_backend_host(FakeSessionBackendServices())
    _, server_transport = memory_transport_pair()
    harness = await runtime.create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )

    assert hosts.of(bot_sender_id("vibe-bot--u1--default", "local_cb-1")) is not None
    assert hosts.of("parent-1") is None
    assert cast(Any, backend_host)._session_hosts is hosts
    assert harness._server._runtime.session_hosts is hosts


@pytest.mark.parametrize(
    "build",
    [
        AppServer,
        adapt_harness_host,
        UnifiedHarnessBackendHostAdapter,
        UnifiedHarnessBackendAdapter,
        VibeProvidedTools.runner_factory,
    ],
)
def test_every_layer_must_be_told_its_session_hosts(build: Any) -> None:
    """A layer left without hosts would treat a host's session as a local one."""
    parameter = inspect.signature(build).parameters["session_hosts"]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty
