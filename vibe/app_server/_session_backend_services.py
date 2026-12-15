from __future__ import annotations

import asyncio
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import JsonValue

from vibe.app_server._account import AccountGateway
from vibe.app_server._identity import IdentityGateway
from vibe.app_server._model import ProtocolModel
from vibe.app_server.models import PublicCallbackEntry
from vibe.app_server.protocol import (
    ClientCapabilities,
    ClientInfo,
    SessionBotApprovalParams,
    SessionPeerArchiveParams,
    SessionPeerArchiveResponse,
    SessionPeerListParams,
    SessionPeerListResponse,
    SessionPeerMarkSeenParams,
    SessionPeerMarkSeenResponse,
    SessionPeerPinParams,
    SessionPeerPinResponse,
    SessionPeerReadParams,
    SessionPeerReadResponse,
    SessionPeerRenameParams,
    SessionPeerRenameResponse,
    SessionPeerRestoreParams,
    SessionPeerRestoreResponse,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
    SessionSpawnParams,
    SessionSpawnResponse,
)
from vibe.core.platform_auth import PlatformCredentialProvider


class SessionBackendServices(Protocol):
    def client_info(self) -> ClientInfo: ...

    def client_capabilities(self) -> ClientCapabilities: ...

    def current_session_id(self) -> str: ...

    def account_gateway(self) -> AccountGateway | None: ...

    def identity_gateway(self) -> IdentityGateway | None: ...

    def task_finished(self, task: asyncio.Task[None]) -> None: ...

    async def notify(self, method: str, params: ProtocolModel) -> None: ...

    async def publish_callback(self, callback: PublicCallbackEntry) -> None: ...

    async def spawn_session(
        self, params: SessionSpawnParams
    ) -> SessionSpawnResponse: ...

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse: ...

    async def read_peer_session(
        self, params: SessionPeerReadParams
    ) -> SessionPeerReadResponse: ...

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse: ...

    async def report_bot_approval(self, params: SessionBotApprovalParams) -> None: ...
    async def tell_peer_session_waiting(
        self, params: SessionPeerWaitingParams
    ) -> None: ...

    async def archive_peer_sessions(
        self, params: SessionPeerArchiveParams
    ) -> SessionPeerArchiveResponse: ...

    async def restore_peer_sessions(
        self, params: SessionPeerRestoreParams
    ) -> SessionPeerRestoreResponse: ...

    async def rename_peer_session(
        self, params: SessionPeerRenameParams
    ) -> SessionPeerRenameResponse: ...

    async def mark_peer_sessions_seen(
        self, params: SessionPeerMarkSeenParams
    ) -> SessionPeerMarkSeenResponse: ...

    async def pin_peer_sessions(
        self, params: SessionPeerPinParams
    ) -> SessionPeerPinResponse: ...


@runtime_checkable
class SessionBackendClientOwner(Protocol):
    """Optional owner of the connection: its entrypoint and reported account."""

    def client_owner(self) -> JsonValue: ...


@runtime_checkable
class SessionBackendLeftTurns(Protocol):
    def left_turns_pending(self) -> Literal["listing"] | frozenset[str] | None: ...


@runtime_checkable
class SessionBackendPlatformCredentials(Protocol):
    def platform_credentials(
        self, api_key_env_var: str
    ) -> PlatformCredentialProvider: ...


@runtime_checkable
class SessionBackendHeldRouting(Protocol):
    async def route_held_request(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None: ...


@runtime_checkable
class SessionBackendLoopNotifications(Protocol):
    def notify_scheduled_loops_changed(self, session_id: str) -> None: ...
