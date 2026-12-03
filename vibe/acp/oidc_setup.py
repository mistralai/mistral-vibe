from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from vibe.app_server.client import AppServerConnectionClosed
from vibe.app_server.host import AppServerHost
from vibe.app_server.protocol import AppServerResponseError

type OidcPollStatus = Literal["waiting", "exchanging", "completed", "failed"]
type HostLoader = Callable[[], Awaitable[AppServerHost]]


class OidcSetupError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class OidcPoll:
    status: OidcPollStatus
    authorization_url: str | None = None
    detail: str | None = None


class OidcSetupPort(Protocol):
    async def start(self) -> str: ...

    async def poll(self, attempt_id: str) -> OidcPoll: ...

    async def cancel(self, attempt_id: str) -> None: ...

    async def clear(self) -> None: ...

    async def has_session(self) -> bool: ...

    async def close(self) -> None: ...


class AppServerOidcSetup:
    """CLI OIDC setup dispatched through the agent's app-server host connection."""

    def __init__(self, host_loader: HostLoader) -> None:
        self._load_host = host_loader

    async def start(self) -> str:
        host = await self._load_host()
        try:
            # ACP browser-auth and browser-auth-delegated only drive the
            # loopback browser flow (authorization_url); device-code support is
            # tracked separately in VIBE-6324.
            response = await host.oidc_start(flow="browser")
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

    async def close(self) -> None:
        pass
