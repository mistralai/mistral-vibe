from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from vibe.app_server.client import AppServerConnectionClosed
from vibe.app_server.host import AppServerHost
from vibe.app_server.protocol import AppServerResponseError
from vibe.setup.auth._oidc_config import (
    OidcFlow,
    OidcFlowFallbackReason,
    OidcFlowPreference,
)

type OidcPollStatus = Literal["waiting", "exchanging", "completed", "failed"]
type HostLoader = Callable[[], Awaitable[AppServerHost]]


class OidcSetupError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class OidcPoll:
    status: OidcPollStatus
    authorization_url: str | None = None
    detail: str | None = None
    verification_uri: str | None = None
    verification_uri_complete: str | None = None
    user_code: str | None = None
    expires_in: int | None = None
    fallback_reason: OidcFlowFallbackReason | None = None

    @property
    def sign_in_url(self) -> str | None:
        return (
            self.authorization_url
            or self.verification_uri_complete
            or self.verification_uri
            or None
        )

    @property
    def flow(self) -> OidcFlow | None:
        if self.authorization_url:
            return "browser"
        if self.verification_uri_complete or self.verification_uri:
            return "device"
        return None


class OidcSetupPort(Protocol):
    async def start(
        self, *, flow: OidcFlowPreference | None = None, delegated: bool = False
    ) -> str: ...

    async def poll(self, attempt_id: str) -> OidcPoll: ...

    async def cancel(self, attempt_id: str) -> None: ...

    async def clear(self) -> None: ...

    async def has_session(self) -> bool: ...

    async def has_any_stored_session(self) -> bool: ...

    async def close(self) -> None: ...


class AppServerOidcSetup:
    """CLI OIDC setup dispatched through the agent's app-server host connection."""

    def __init__(self, host_loader: HostLoader) -> None:
        self._load_host = host_loader

    async def start(
        self, *, flow: OidcFlowPreference | None = None, delegated: bool = False
    ) -> str:
        host = await self._load_host()
        try:
            response = await host.oidc_start(flow=flow, delegated=delegated)
        except AppServerResponseError as exc:
            raise OidcSetupError(exc.error.message) from None
        except AppServerConnectionClosed as exc:
            raise OidcSetupError(str(exc)) from None
        return response.attempt_id

    async def poll(self, attempt_id: str) -> OidcPoll:
        host = await self._load_host()
        try:
            response = await host.oidc_poll(attempt_id)
        except AppServerResponseError as exc:
            raise OidcSetupError(exc.error.message) from None
        except AppServerConnectionClosed as exc:
            raise OidcSetupError(str(exc)) from None
        return OidcPoll(
            status=response.status,
            authorization_url=response.authorization_url,
            detail=response.detail,
            verification_uri=response.verification_uri,
            verification_uri_complete=response.verification_uri_complete,
            user_code=response.user_code,
            expires_in=response.expires_in,
            fallback_reason=response.fallback_reason,
        )

    async def cancel(self, attempt_id: str) -> None:
        host = await self._load_host()
        try:
            await host.oidc_cancel(attempt_id)
        except AppServerResponseError as exc:
            raise OidcSetupError(exc.error.message) from None
        except AppServerConnectionClosed as exc:
            raise OidcSetupError(str(exc)) from None

    async def clear(self) -> None:
        host = await self._load_host()
        try:
            await host.oidc_clear()
        except AppServerResponseError as exc:
            raise OidcSetupError(exc.error.message) from None
        except AppServerConnectionClosed as exc:
            raise OidcSetupError(str(exc)) from None

    async def has_session(self) -> bool:
        from vibe.setup.auth._oidc_runtime import has_stored_oidc_session

        return await asyncio.to_thread(has_stored_oidc_session)

    async def has_any_stored_session(self) -> bool:
        from vibe.setup.auth._oidc_credentials import (
            OidcCredentialStore,
            OidcStorageError,
        )

        try:
            return await asyncio.to_thread(OidcCredentialStore().has_any_stored_session)
        except OidcStorageError as exc:
            raise OidcSetupError(str(exc)) from None

    async def close(self) -> None:
        pass
