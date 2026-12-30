from __future__ import annotations

from typing import Any, Literal, override

from acp import Agent as AcpAgent
from acp.meta import AGENT_METHODS
from acp.schema import (
    ArchiveSessionResponse,
    AuthStatusResponse,
    DisableProviderResponse,
    ListProvidersResponse,
    SessionOptionsResponse,
    SessionStatusResponse,
    SetProviderResponse,
    UnarchiveSessionResponse,
)

from vibe.acp.exceptions import NotImplementedMethodError


class UnsupportedAgentMethods(AcpAgent):
    """ACP methods Vibe lacks: requests get method-not-found, notifications are ignored."""

    @override
    async def archive_session(
        self, session_id: str, **kwargs: Any
    ) -> ArchiveSessionResponse:
        raise NotImplementedMethodError(AGENT_METHODS["session_archive"])

    @override
    async def unarchive_session(
        self, session_id: str, **kwargs: Any
    ) -> UnarchiveSessionResponse:
        raise NotImplementedMethodError(AGENT_METHODS["session_unarchive"])

    @override
    async def session_status(
        self, session_id: str, **kwargs: Any
    ) -> SessionStatusResponse:
        raise NotImplementedMethodError(AGENT_METHODS["session_status"])

    @override
    async def session_options(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        session_id: str | None = None,
        **kwargs: Any,
    ) -> SessionOptionsResponse:
        raise NotImplementedMethodError(AGENT_METHODS["session_options"])

    @override
    async def auth_status(self, **kwargs: Any) -> AuthStatusResponse:
        raise NotImplementedMethodError(AGENT_METHODS["auth_status"])

    @override
    async def list_providers(self, **kwargs: Any) -> ListProvidersResponse:
        raise NotImplementedMethodError(AGENT_METHODS["providers_list"])

    @override
    async def set_provider(
        self,
        provider_id: str,
        api_type: Literal["anthropic"]
        | Literal["openai"]
        | Literal["azure"]
        | Literal["vertex"]
        | Literal["bedrock"]
        | str,
        base_url: str,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> SetProviderResponse:
        raise NotImplementedMethodError(AGENT_METHODS["providers_set"])

    @override
    async def disable_provider(
        self, provider_id: str, **kwargs: Any
    ) -> DisableProviderResponse:
        raise NotImplementedMethodError(AGENT_METHODS["providers_disable"])

    @override
    async def notify_mcp(
        self,
        server_id: str,
        request_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        return None
